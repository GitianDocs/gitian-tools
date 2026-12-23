#!/usr/bin/env python3
"""harvest.py -- PostToolUse harvester for the gitian-kb plugin's nudge layer.

Invoked as a single python3 process (stdin passed straight through, unread by harvest.sh) by
harvest.sh, itself registered as a PostToolUse hook matching the KB server's tool namespace
(`mcp__(plugin_gitian-kb_)?[gG][iI][tT][iI][aA][nN]-[kK][bB]__.*`, see kb_tool.py) or ReadMcpResourceTool --
never the code server's tools, whose names a looser pattern would also catch.
Passively mines every gitian-kb MCP call for state worth remembering across turns/sessions: the
vocab revision of the KB it concerns and a cached snapshot of that KB's topic list (each KB has its
own of both, see `_counted_kb`), discipline counters (gitianReads, publishes), and publish/append
timestamps -- all folded into the shared state file (see state.py) behind a single locked
read-modify-write per invocation.

It is also the one place that learns a KB write LANDED, which is what moves the activity ledger's
checkpoint (ledger.py): a successful CONTENT write (`CONTENT_WRITE_TOOLS`, or a batch_write that
landed one) calls `ledger.apply_content_write` inside that same locked write, so the activity the
write covers is pruned in the same breath the publish is counted. Who wrote decides how far it
covers: the payload's `agent_id` (set only for a subagent's call, i.e. the scribe) marks a
delegated write, which covers only what its brief could have held. Vocabulary writes and
retractions never move the checkpoint.

Fail-open, silent-always for the harvest pass proper: vocab/read/publish tracking never prints
anything. The one exception is the mint-description follow-up (see `mint_followup()` below): the
first time a session sees a given auto-minted (organic, undescribed) topic slug in a gitian
response's `organic_topics_minted` warning, it emits one PostToolUse additionalContext line
naming it; a slug already in this session's `mintPrompted` stays silent forever after. Any
exception anywhere is swallowed by the top-level guard below and the process always exits 0
(matches state.py's own fail-open contract).

Run directly: python3 harvest.py < envelope.json
Tests: plugins/gitian-kb/hooks/tests/test_harvest.py (drives it via harvest.sh, end to end).
"""

import json
import re
import sys

# harvest.py always runs as a script file (never `python3 -c ...`), so Python has already put
# its own directory at sys.path[0] -- `import state` below resolves state.py as a sibling module
# without any path manipulation (see state.py's own docstring: "sibling hook glue can `import
# state` directly rather than shelling out").
import kb_tool
import ledger as ledger_mod
import plugin_update
import server_url
import state as state_mod

# Tools whose NAME alone makes a call an orientation read. `read_resource` is deliberately ABSENT:
# it is the server's own resource-read tool -- the only channel a plugin SUBAGENT has, since it
# carries no ReadMcpResourceTool in its registry -- but four of its five uris are the STATIC
# `gitian-kb://format/*` publish-format instructions, which expose no KB content whatsoever.
# Crediting those would let any scribe dispatch satisfy the parent's orientation check ("has
# anything in this session looked at the KB yet") with no sweep having happened. Only
# `gitian-kb://vocab` is real KB content, and `_is_vocab_read` credits it below -- matching the
# other spelling of the same read, `ReadMcpResourceTool`, which has never counted for a format uri
# either.
READ_SUFFIXES = (
    "get",
    "search",
    "list",
    "neighbors",
    "topic",
    "history",
    "changes",
    "file_intents",
)
# patch_doc/patch_memory ARE writes to the KB -- they carry no body, but they revise an item and
# are the scribe's normal revision path, so a session whose whole KB contribution was a patch must
# not read as "nothing published". batch_write is a write too: it carries up to 25 of the above in
# one call, so a scribe that imported a corpus through it has published exactly as much as one that
# made 25 calls. Its envelope has no top-level `slug`, which is why _publish_outcome reads a batch
# by its results.
PUBLISH_MARKERS = (
    "publish_doc",
    "publish_memory",
    "publish_entry",
    "publish_topic",
    "publish_category",
    "append_entry",
    "patch_doc",
    "patch_memory",
    "batch_write",
)
APPEND_MARKERS = ("append_entry", "publish_entry")
RETRACT_MARKERS = ("retract_item", "retract_topic")
# The writes that put CONTENT in the KB -- an exact match on the bare tool name, and exactly the
# tools batch_write runs. Only these can cover what a session did: publish_topic and
# publish_category shape the vocabulary, a retraction or move decides what survives, and none of
# them records any of the work, so a session that only described a topic still owes the KB its
# journal. Matching the bare name (never a substring) keeps `publish_topic` out by construction.
CONTENT_WRITE_TOOLS = (
    "publish_doc",
    "publish_memory",
    "publish_entry",
    "append_entry",
    "patch_doc",
    "patch_memory",
)
MAX_TOPICS = 200
# Every hook call reads and rewrites the state file, so only the vocabularies read last are kept.
MAX_VOCABULARIES = 8
VOCABULARY_FIELDS = ("topics", "undescribedTopics", "vocabFetchedAt")

# Fallback regex for the ORIGINAL, unnested/top-level shape (e.g. a test fixture or a future
# transport that puts this field directly on the envelope/response, not inside an MCP content
# block). A REAL MCP tool response nests the server's JSON as an ESCAPED STRING inside
# {"content": [{"type": "text", "text": "{\"vocab_rev\": 19, ...}"}]} -- this pattern never
# matches THAT text (the escaped `\"` breaks the literal `"vocab_rev"` match), which is why
# _max_vocab_rev below ALSO decodes and structurally inspects each content block via
# _decoded_blocks. Kept here as the fallback for the unnested shape.
VOCAB_REV_RE = re.compile(r'"vocab_rev"\s*:\s*(\d+)')

# The mint-description follow-up: the live server warning is an object
# {"code": "organic_topics_minted", "path": "topics", "note": "auto-minted as organic, live
# immediately: <slug>[, <slug>...]"} -- slugs live in the prose `note`, not as a structured
# array. `_find_mint_warnings` also tolerates a hypothetical/forward-compatible shape where
# "organic_topics_minted" is itself a JSON member holding the slugs directly (list of strings,
# list of {"slug": ...} objects, or a dict nesting either under a wrapper key) -- kept as a
# defensive fallback, even though it isn't what the server emits today.
MINT_WARNING_CODE = "organic_topics_minted"
MINT_SLUG_TOKEN_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")  # the kebab shape the server accepts


def _parse_stdin():
    """Read the whole hook-input envelope. Unparsable/non-object stdin -> ({}, raw text)."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    return raw, payload


def _is_gitian_call(tool_name, tool_input):
    """Guard: a call to a tool of the gitian KB server under either spelling (`read_resource`
    included) -- never the code server's tools, which also carry "gitian" in their names -- or a
    ReadMcpResourceTool read of a gitian-kb:// resource."""
    if kb_tool.is_kb_tool(tool_name):
        return True
    if tool_name == "ReadMcpResourceTool":
        uri = tool_input.get("uri")
        return isinstance(uri, str) and uri.startswith("gitian-kb://")
    return False


def _is_vocab_read(tool_name, tool_input):
    """Either spelling of the same read: a ReadMcpResourceTool read of gitian-kb://vocab (what a
    primary session does) or the server's `read_resource` tool called with that uri (what a
    subagent must do -- it has no resource-read tool). Both carry the uri in `tool_input.uri`.
    Their RESPONSES differ, though, and _extract_topics handles both: ReadMcpResourceTool answers
    `contents: [{text: "<vocab json>"}]`, while the tool answers `content: [{text: "<json of
    {uri, mimeType, text}>"}]` -- the vocabulary one level deeper, inside `text`.

    This is also the ONLY `read_resource` uri that earns an orientation read (see READ_SUFFIXES):
    the other four are the static format docs."""
    if not isinstance(tool_name, str):
        return False
    if tool_name != "ReadMcpResourceTool" and not tool_name.endswith("read_resource"):
        return False
    uri = tool_input.get("uri")
    return isinstance(uri, str) and "gitian-kb://vocab" in uri


def _is_read_call(tool_name, is_vocab_read):
    if is_vocab_read:
        return True
    if not isinstance(tool_name, str):
        return False
    # publish_topic/retract_topic both end in the "topic" read-suffix -- a publish or retract call
    # takes precedence over the suffix match so it isn't double-counted as an orientation read.
    if _is_publish_call(tool_name) or _is_retract_call(tool_name):
        return False
    return any(tool_name.endswith(suffix) for suffix in READ_SUFFIXES)


def _is_publish_call(tool_name):
    return isinstance(tool_name, str) and any(marker in tool_name for marker in PUBLISH_MARKERS)


def _is_append_call(tool_name):
    return isinstance(tool_name, str) and any(marker in tool_name for marker in APPEND_MARKERS)


def _is_retract_call(tool_name):
    return isinstance(tool_name, str) and any(marker in tool_name for marker in RETRACT_MARKERS)


def _text_blocks(tool_response):
    """Every text block in a tool response, across the three shapes it arrives in.

    The one Claude Code ACTUALLY hands a PostToolUse hook for an MCP tool call is a BARE LIST of
    content blocks -- [{"type": "text", "text": "<json>"}] -- captured from a live hook payload
    (Claude Code 2.1.272). Until 0.22.0 only the dict shapes below were read, so on real tool
    traffic this returned nothing: `vocab_rev` was never harvested, no write was ever counted (the
    Stop reminder then claimed "nothing published" in sessions that had published), and no mint
    follow-up ever fired -- while every test passed, because every fixture used the dict shape.
    The dict shapes stay: {"content": [...]} is the MCP wire envelope, and {"contents": [...]} is
    what a resource read (ReadMcpResourceTool) answers with."""
    blocks = []

    def collect(items):
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    blocks.append(item["text"])

    if isinstance(tool_response, list):
        collect(tool_response)
    elif isinstance(tool_response, dict):
        for key in ("content", "contents"):
            collect(tool_response.get(key))
    return blocks


def _decoded_blocks(tool_response):
    """Yield each `_text_blocks` entry that successfully json.loads-decodes. A REAL MCP tool
    response nests the server's actual JSON payload as an ESCAPED STRING inside a content block
    -- {"content": [{"type": "text", "text": "{\\"vocab_rev\\": 19, ...}"}]} -- so a plain regex
    or substring check run over the JSON-rendered envelope never sees an unescaped '"vocab_rev"'
    or '"isError": true'; it sees '\\"vocab_rev\\"' instead, which doesn't match. Decoding each
    block and inspecting the resulting object structurally (see _max_vocab_rev and
    _envelope_candidates below) is what actually reaches the server's real fields. A block that
    fails to parse is skipped, never raised."""
    for text in _text_blocks(tool_response):
        try:
            parsed = json.loads(text)
        except Exception:
            continue
        yield parsed


def _max_vocab_rev(raw_text, tool_response):
    """max() over every vocab_rev found anywhere: the raw-stdin regex (the original, unnested/
    top-level shape -- kept as a fallback, scoped to the whole raw envelope) PLUS a top-level
    "vocab_rev" int found inside any successfully-decoded nested text block (the real MCP wire
    shape -- see _decoded_blocks). None when nothing is found either way."""
    candidates = [int(m) for m in VOCAB_REV_RE.findall(raw_text)]
    for parsed in _decoded_blocks(tool_response):
        if isinstance(parsed, dict):
            rev = parsed.get("vocab_rev")
            if isinstance(rev, int) and not isinstance(rev, bool):
                candidates.append(rev)
    if not candidates:
        return None
    try:
        return max(candidates)
    except Exception:
        return None


def _envelope_candidates(tool_response):
    """Every dict that could be the server's own response envelope, best evidence first: each
    successfully-decoded nested content block (the REAL MCP wire shape) and then, as the
    documented fallback for the unnested/top-level shape, the tool_response itself. Scoped to the
    response -- never tool_input -- so a request body that merely quotes an error code as prose
    can neither forge a failure nor forge a success."""
    candidates = [p for p in _decoded_blocks(tool_response) if isinstance(p, dict)]
    if isinstance(tool_response, dict):
        candidates.append(tool_response)
    return candidates


def _is_failure_envelope(payload):
    """Every refusal the server can answer a write with is `errResult({error: "<code>", ...})`
    -- a STRING `error`, which is the ONE field they all share: `rev_conflict`,
    `base_rev_required`, `edit_no_match`, `patch_conflict`, `validation_failed`, `not_found`,
    `slug_taken`, `forbidden`, `internal`. `ok: false` is the repository layer's own internal
    spelling and `isError` the MCP transport's, both accepted so a shape that surfaces either one
    instead reads as the failure it is."""
    if isinstance(payload.get("error"), str) and payload["error"].strip():
        return True
    if payload.get("ok") is False:
        return True
    return payload.get("isError") is True


def _written_slug(payload):
    """The slug a success envelope names, or None. Normally the top-level `slug`; a batched
    `publish_topic` answers `{topics: [{slug, state, degree}, ...], landed_in}` instead -- no
    top-level slug, but each entry names what was written, so the first one is the proof."""
    slug = payload.get("slug")
    if isinstance(slug, str) and slug:
        return slug
    topics = payload.get("topics")
    if isinstance(topics, list):
        for entry in topics:
            if isinstance(entry, dict) and isinstance(entry.get("slug"), str) and entry["slug"]:
                return entry["slug"]
    return None


def _is_success_envelope(payload):
    """POSITIVE evidence that a write landed. Every successful write answers with the item's
    `slug` (a publish's or a patch's, and publish_topic's own `{slug, state, degree, landed_in}`),
    and the publish/patch/append tails add a numeric `rev`. `rev` is therefore required to be
    numeric only WHEN PRESENT -- publish_topic mints a topic with no revision number at all -- while
    the slug is unconditional: with no slug there is nothing to say was written, and the whole point
    of reading success positively is that "no failure marker found" is not evidence of one."""
    if _written_slug(payload) is None:
        return False
    rev = payload.get("rev")
    if rev is not None and (isinstance(rev, bool) or not isinstance(rev, (int, float))):
        return False
    return True


def _is_batch_envelope(payload):
    """`batch_write`'s answer: `{results: [...], succeeded: N, failed: M}`. The two counters are
    required alongside the list so an ordinary payload that merely has a `results` key -- a `search`
    response, say -- is never read as one."""
    return (
        isinstance(payload.get("results"), list)
        and _is_int(payload.get("succeeded"))
        and _is_int(payload.get("failed"))
    )


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _landed_batch_entries(payload):
    """The batch's `results` entries that really changed the KB, in operation order: `ok: true`,
    carrying an item slug (the same positive evidence a standalone write is judged on), and not
    the `unchanged: true` no-op a write whose content already matched the head reports -- which,
    standalone or batched, records nothing."""
    return [
        entry
        for entry in payload["results"]
        if isinstance(entry, dict)
        and entry.get("ok") is True
        and _is_success_envelope(entry)
        and entry.get("unchanged") is not True
    ]


def _batch_landed_a_tool(tool_input, tool_response, tools):
    """True when one of a batch_write's operations that LANDED (see _landed_batch_entries) was a
    call of one of `tools`. The response does not name each result's tool, so the operation is read
    back off `tool_input` by the result's `index`; a result whose index points at nothing, or an
    input with no operations list, proves nothing and reads as False."""
    operations = tool_input.get("operations")
    if not isinstance(operations, list):
        return False
    for payload in _envelope_candidates(tool_response):
        if not _is_batch_envelope(payload):
            continue
        for entry in _landed_batch_entries(payload):
            index = entry.get("index")
            if not _is_int(index) or not 0 <= index < len(operations):
                continue
            operation = operations[index]
            if isinstance(operation, dict) and operation.get("tool") in tools:
                return True
    return False


def _batch_landed_an_append(tool_name, tool_input, tool_response):
    """True when `tool_name` is a batch_write and one of the operations that landed was a journal
    write (`append_entry`/`publish_entry`). The commit-nudge damper keys on `lastAppendAt`, and a
    journal entry written through a batch is exactly the entry it is asking about."""
    if "batch_write" not in tool_name:
        return False
    return _batch_landed_a_tool(tool_input, tool_response, APPEND_MARKERS)


def _is_content_write(tool_name, tool_input, tool_response):
    """Whether a write that already counted as a publish (see _publish_outcome) put CONTENT in the
    KB, i.e. one of `CONTENT_WRITE_TOOLS`. A batch_write is one only when an operation that
    landed was such a call -- the same landed-only reading that makes a batch a publish at all, so
    a batch whose every write was refused or unchanged never moves the ledger's checkpoint."""
    bare = kb_tool.kb_tool_name(tool_name)
    if bare in CONTENT_WRITE_TOOLS:
        return True
    if bare == "batch_write":
        return _batch_landed_a_tool(tool_input, tool_response, CONTENT_WRITE_TOOLS)
    return False


def _publish_outcome(tool_response):
    """The success envelope a write actually landed, or None when it recorded nothing. A failure
    anywhere in the response wins outright: an envelope that is BOTH (a decoded error block plus
    a slug-bearing sibling) is a failure, since the failure is the specific claim.

    A no-op does NOT count. The server reports a write whose content already matched the head as an
    ordinary success envelope carrying `unchanged: true` -- nothing was stored, so the session
    contributed nothing to the KB, and the ledger checkpoint this feeds would prune activity no
    write covers. Counting it would also hand an agent a way to buy that silence by re-sending an
    old body verbatim. The envelope's `vocab_rev` is still harvested; only the publish counter, the
    publish timestamps and the checkpoint abstain."""
    success = None
    for payload in _envelope_candidates(tool_response):
        if _is_failure_envelope(payload):
            return None
        if success is not None:
            continue
        if _is_batch_envelope(payload):
            # A batch is a SUCCESS as a call even when some operations failed -- the failures are
            # inside `results`, never on the envelope -- so it counts as a publish exactly when at
            # least one operation landed a change, and names the last such operation's slug.
            landed = _landed_batch_entries(payload)
            success = landed[-1] if landed else None
        elif _is_success_envelope(payload):
            success = payload
    if success is None:
        return None
    if success.get("unchanged") is True:
        return None
    return success


def _topics_from(obj):
    if isinstance(obj, dict):
        topics = obj.get("topics")
        if isinstance(topics, list):
            return topics
    return None


def _nested_resource_payload(parsed):
    """The resource document inside a `read_resource` TOOL response. That tool answers
    `jsonResult({uri, mimeType, text})`, so the vocabulary is JSON-encoded TWICE: once as the
    resource's own `text`, and again as the content block's `text`. A reader that decodes one level
    lands on `{"uri": ..., "mimeType": ..., "text": "{\\"topics\\": [...]}"}` and finds no `topics`
    key at all -- which is why the vocab cache silently stopped filling the moment subagents started
    reading the vocabulary through the tool instead of through `ReadMcpResourceTool` (whose
    `contents[].text` IS the document, one level shallower).
    None when this block isn't that shape, or its inner text isn't JSON."""
    if not isinstance(parsed, dict):
        return None
    inner = parsed.get("text")
    if not isinstance(inner, str):
        return None
    try:
        return json.loads(inner)
    except Exception:
        return None


def _vocab_payload(tool_response):
    """The vocabulary document itself -- the dict carrying a `topics` list -- inside a vocab read's
    response: try json.loads on each content block's text field, then, for the `read_resource`
    tool's doubly-encoded envelope, on the resource payload nested inside it; fall back to the
    whole response; None on total failure (harvest nothing). `topics` and `default_kb` are both
    top-level members of this one document, so both are read off the same parse."""
    for text in _text_blocks(tool_response):
        try:
            parsed = json.loads(text)
        except Exception:
            continue
        if _topics_from(parsed) is not None:
            return parsed
        nested = _nested_resource_payload(parsed)
        if _topics_from(nested) is not None:
            return nested
    try:
        parsed = tool_response if isinstance(tool_response, dict) else json.loads(tool_response)
    except Exception:
        return None
    return parsed if _topics_from(parsed) is not None else None


def _extract_topics(tool_response):
    """The vocabulary's `topics` list, or None when the response carries no vocabulary."""
    return _topics_from(_vocab_payload(tool_response))


def _normalize_default_kb(raw):
    """`default_kb` as the vocabulary advertises it -- `{kb, source, unavailable?}` where `source`
    is "connection" (a human chose this KB for the connection) or "home" -- reduced to exactly
    those fields, or None for anything else (an older server that advertises none, or a shape this
    hook does not know). None is cached as ABSENCE: a server rolled back to one with no `default_kb`
    must stop earning whatever the cached value used to allow (routing_guard.py reads it)."""
    if not isinstance(raw, dict):
        return None
    kb = raw.get("kb")
    source = raw.get("source")
    if not isinstance(kb, str) or not kb or source not in ("connection", "home"):
        return None
    normalized = {"kb": kb, "source": source}
    unavailable = raw.get("unavailable")
    if isinstance(unavailable, str) and unavailable:
        normalized["unavailable"] = unavailable
    return normalized


def _normalize_topics(raw_topics):
    normalized = []
    for entry in raw_topics:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        description = entry.get("description")
        if not isinstance(description, str):
            # The vocabulary's `view: "index"` read carries `summary` (the description's first
            # sentence, null when there is none) instead of `description`. Without this fallback
            # every topic of an index read would be cached as an undescribed stub.
            summary = entry.get("summary")
            description = summary if isinstance(summary, str) else ""
        degree = entry.get("degree")
        if not isinstance(degree, (int, float)) or isinstance(degree, bool):
            degree = 0
        normalized.append({"slug": slug, "description": description, "degree": degree})
    return normalized[:MAX_TOPICS]


def _tombstoned_topics(vocab, live):
    """The index view lists live topics only and names the retracted ones in `tombstoned`. The
    full view carried them inside `topics`, so the near-miss lint saw those slugs; cache each one
    as a bare entry (description "", degree 0) so it still does. Skips a slug already cached."""
    raw = vocab.get("tombstoned") if isinstance(vocab, dict) else None
    if not isinstance(raw, list):
        return []
    seen = set(t["slug"] for t in live)
    entries = []
    for slug in raw:
        if isinstance(slug, str) and slug and slug not in seen:
            seen.add(slug)
            entries.append({"slug": slug, "description": "", "degree": 0})
    return entries


def _landing(result):
    """The label of the KB one operation of a batch landed in, None for one that did not land."""
    if not isinstance(result, dict) or result.get("ok") is not True:
        return None
    return result["landed_in"] if isinstance(result.get("landed_in"), str) else None


def _counted_kb(tool_name, tool_input, tool_response, is_vocab_read, vocab):
    """The label of the KB whose counter an answer's `vocab_rev` is: "" for the connection's default,
    None when the call does not tell.

    A write is counted where it landed (`landed_in`), a vocabulary read where the document says it
    is from, any other read where its `kb` says. A batch has one counter, so it is counted only when
    all of it landed in one KB or none of it did. Otherwise the answer does not say whose counter it
    is: a server gives that of the first KB it wrote to, and the local node, which splits a batch by
    server, that of a KB of its own. The next read or single write brings the right number.
    The `kb` an ITEM comes back with decides nothing: a `get` without `kb` can find one in another
    KB and still carries the default's counter. Nor does the `kb` of a format doc or of whoami,
    which the server ignores, or an address (`owner@server/kb`), which may name a KB on another
    server and is then answered with the default's counter here."""
    if vocab is not None and state_mod.kb_key(vocab.get("kb")):
        return vocab["kb"]
    if kb_tool.kb_tool_name(tool_name) == "read_resource" and not is_vocab_read:
        return ""
    for payload in _envelope_candidates(tool_response):
        if _is_batch_envelope(payload):
            landings = set(_landing(result) for result in payload["results"])
            if len(landings) > 1:
                return None
            payload = {"landed_in": landings.pop()} if landings else {}
        if isinstance(payload.get("landed_in"), str):
            return payload["landed_in"]
    named = tool_input.get("kb")
    if not isinstance(named, str):
        return ""
    return None if "@" in named else named


def harvest(raw_text, payload):
    """Pure computation over the parsed envelope -> an effect dict describing what to write, or
    None if the guard fails or there is nothing worth harvesting. Never touches the state file."""
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    tool_response = payload.get("tool_response")
    sid = payload.get("session_id")

    if not _is_gitian_call(tool_name, tool_input):
        return None
    if not isinstance(sid, str) or not sid:
        return None

    is_vocab_read = _is_vocab_read(tool_name, tool_input)
    vocab = _vocab_payload(tool_response) if is_vocab_read else None
    kb = _counted_kb(tool_name, tool_input, tool_response, is_vocab_read, vocab)
    server_updates = {}
    kb_updates = {}

    vocab_rev = _max_vocab_rev(raw_text, tool_response) if kb is not None else None
    if vocab_rev is not None:
        kb_updates["vocabRev"] = vocab_rev

    # The server advertises the current plugin version on every success envelope; cache it so the
    # NEXT session's SessionStart can compare without a network call (see plugin_update.py).
    plugin_latest = plugin_update.latest_from_blocks(_decoded_blocks(tool_response))
    if plugin_latest is not None:
        server_updates["pluginLatest"] = plugin_latest

    if vocab is not None:
        # Cached beside the topics, from the same read, and overwritten (never merged) each
        # time: the most recent observation is the truth.
        server_updates["defaultKb"] = _normalize_default_kb(vocab.get("default_kb"))
        if kb is not None:
            normalized = _normalize_topics(_topics_from(vocab))
            tombstoned = _tombstoned_topics(vocab, normalized)
            kb_updates["topics"] = (normalized + tombstoned)[:MAX_TOPICS]
            kb_updates["vocabFetchedAt"] = state_mod.now_iso()
            # A retracted topic is not a stub waiting for a description, so the tombstoned entries
            # stay out of this list even though they are cached with an empty one.
            kb_updates["undescribedTopics"] = [
                t["slug"] for t in normalized if not t["description"]
            ]

    incr_reads = _is_read_call(tool_name, is_vocab_read)

    incr_publishes = False
    content_write = False
    if _is_publish_call(tool_name):
        success = _publish_outcome(tool_response)
        if success is not None:
            incr_publishes = True
            server_updates["lastPublishAt"] = state_mod.now_iso()
            # The slug comes from the success envelope itself rather than from a regex sweep over
            # the response: a refusal carries the item's slug too (revConflictError /
            # baseRevRequiredError both name it), so "the first slug anywhere in the response"
            # would happily record a write that never happened.
            server_updates["lastPublishSlug"] = _written_slug(success)
            if _is_append_call(tool_name) or _batch_landed_an_append(
                tool_name, tool_input, tool_response
            ):
                server_updates["lastAppendAt"] = state_mod.now_iso()
            content_write = _is_content_write(tool_name, tool_input, tool_response)

    if not server_updates and not kb_updates and not incr_reads and not incr_publishes:
        return None

    return {
        "server_key": server_url.server_key(),
        "server_updates": server_updates,
        "kb": kb,
        "kb_updates": kb_updates,
        "session_id": sid,
        "session_vocab_rev": vocab_rev,
        "incr_reads": incr_reads,
        "incr_publishes": incr_publishes,
        # The ledger checkpoint (apply_effect): `agent_id` rides along only to say WHO wrote --
        # it is set for a subagent's call, i.e. the scribe, whose write covers less than the
        # primary's.
        "content_write": content_write,
        "agent_id": payload.get("agent_id") if content_write else None,
    }


def _as_counter(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _touch_server(state, key):
    servers = state.setdefault("servers", {})
    server = servers.get(key)
    if not isinstance(server, dict):
        server = {}
        servers[key] = server
    return server


def _touch_kb(server, key):
    """The record of the KB filed under `key` (state.py's kb_record), created when it is new."""
    if not isinstance(server.get("kbs"), dict):
        server["kbs"] = {}
    record = server["kbs"][key] = state_mod.kb_record(server, key)
    return record


def _key_of(server, label):
    """The key of the KB called `label`, "" being the connection's default."""
    return state_mod.kb_key(label) or state_mod.default_kb_key(server)


def _drop_old_vocabularies(server):
    """Keep the MAX_VOCABULARIES read last. The counters stay: they cost nothing."""
    read = [r for r in server["kbs"].values() if isinstance(r, dict) and r.get("vocabFetchedAt")]
    read.sort(key=lambda record: str(record["vocabFetchedAt"]), reverse=True)
    for record in read[MAX_VOCABULARIES:]:
        for field in VOCABULARY_FIELDS:
            record.pop(field, None)


def _touch_session(state, sid):
    sessions = state.setdefault("sessions", {})
    session = sessions.get(sid)
    if not isinstance(session, dict):
        session = {}
        sessions[sid] = session
    state_mod.ensure_session_shape(session)
    return session


def _checkpoint_content_write(session, agent_id):
    """Move the session's ledger checkpoint for a content write that landed (ledger.py decides how
    far: the primary's own write covers up to now, a subagent's only what its brief could have
    held). Runs inside apply_effect's one locked write. The ledger is advice layered on top of this
    harvest, so a fault in it is swallowed here instead of aborting the write -- which would cost
    the vocab cache, the counters and the publish timestamps this same call also carries."""
    try:
        ledger_mod.apply_content_write(
            session, ledger_mod.utcnow(), delegated=bool(agent_id), agent_id=agent_id
        )
    except Exception:
        pass


def apply_effect(effect):
    """One locked read-modify-write applying every field the effect describes."""
    if effect is None:
        return
    path = state_mod.state_path()

    def mutate():
        state = state_mod.load(path)

        server_updates = effect["server_updates"]
        kb_updates = effect["kb_updates"]
        kb = None
        if server_updates or kb_updates:
            server = _touch_server(state, effect["server_key"])
            default = state_mod.default_kb_key(server)
            # pluginLatest is overwritten, never max()ed: the most recent observation is the
            # truth (a rolled-back server advertising an older version must stop the nudge).
            for field in ("lastPublishAt", "lastPublishSlug", "lastAppendAt", "pluginLatest",
                          "defaultKb"):
                if field in server_updates:
                    if server_updates[field] is None:
                        server.pop(field, None)  # an observed ABSENCE clears the cache
                    else:
                        server[field] = server_updates[field]
            if state_mod.default_kb_key(server) != default:
                # Another KB is the default than was thought, so calls that named none may have
                # filed its counter under the old one.
                state_mod.kb_record(server, default).pop("vocabRev", None)
            # Before 0.37.0 the server had one of each, whichever KB it was from.
            for field in VOCABULARY_FIELDS + ("vocabRev",):
                server.pop(field, None)
        if kb_updates:
            kb = _key_of(server, effect["kb"])
            record = _touch_kb(server, kb)
            before = _as_counter(record.get("vocabRev"))
            record.update(kb_updates)
            if "vocabRev" in kb_updates:
                record["vocabRev"] = max(kb_updates["vocabRev"], before)
            if "topics" in kb_updates:
                _drop_old_vocabularies(server)

        if effect["session_vocab_rev"] is not None or effect["incr_reads"] or effect["incr_publishes"]:
            session = _touch_session(state, effect["session_id"])
            if effect["session_vocab_rev"] is not None:
                last_seen = session.get("lastSeenVocabRev")
                last_seen = last_seen if isinstance(last_seen, dict) else {}
                bucket = last_seen.get(effect["server_key"])
                bucket = dict(bucket) if isinstance(bucket, dict) else {}
                bucket[kb] = max(effect["session_vocab_rev"], _as_counter(bucket.get(kb)))
                last_seen[effect["server_key"]] = bucket
                session["lastSeenVocabRev"] = last_seen
            if effect["incr_reads"]:
                session["gitianReads"] = _as_counter(session.get("gitianReads")) + 1
            if effect["incr_publishes"]:
                session["publishes"] = _as_counter(session.get("publishes")) + 1
            if effect.get("content_write"):
                _checkpoint_content_write(session, effect.get("agent_id"))
            session["updatedAt"] = state_mod.now_iso()

        state_mod.save(path, state_mod.finalize(state))

    state_mod.with_lock(path, mutate)


def _find_mint_warnings(node, landed_in=""):
    """Every organic_topics_minted warning in a parsed JSON value, wherever it nests, in the order
    the response lists them; [] when it holds none. All of them, not the first: a batch_write
    answers with one warning per operation that minted, and the follow-up names every new slug.
    Two shapes are recognized:
      - {"kind": "warning", "note": <str>} -- a LintWarning-shaped object with
        code == "organic_topics_minted" and a string `note` (the real server shape: slugs are
        prose inside the note, e.g. "...live immediately: a, b").
      - {"kind": "member", "value": <any>} -- a dict literally keyed "organic_topics_minted"
        (defensive fallback for a hypothetical structured shape; not what the server emits today).
    Each carries as `kb` the `landed_in` of the write it came with, "" when that names none.
    Also descends into string values that themselves parse as JSON, since MCP tool responses
    nest a JSON-encoded string inside {"content": [{"type": "text", "text": "<json>"}]}."""
    found = []
    children = []
    if isinstance(node, dict):
        if isinstance(node.get("landed_in"), str):
            landed_in = node["landed_in"]
        if node.get("code") == MINT_WARNING_CODE and isinstance(node.get("note"), str):
            return [{"kind": "warning", "note": node["note"], "kb": landed_in}]
        if MINT_WARNING_CODE in node:
            found.append({"kind": "member", "value": node[MINT_WARNING_CODE], "kb": landed_in})
        children = [value for key, value in node.items() if key != MINT_WARNING_CODE]
    elif isinstance(node, list):
        children = node
    elif isinstance(node, str):
        try:
            parsed = json.loads(node)
        except Exception:
            return []
        if isinstance(parsed, (dict, list)):
            children = [parsed]
    for child in children:
        found.extend(_find_mint_warnings(child, landed_in))
    return found


def _slugs_from_note(note):
    """The real warning's note is prose ending in "...: slug1, slug2" -- take the text after the
    last colon, split on commas, and keep only tokens that look like a real kebab-case topic slug
    (the shape the server accepts). A note that doesn't match this shape at all yields no tokens --
    never a crash, never a garbage slug."""
    tail = note.rsplit(":", 1)[-1]
    tokens = [tok.strip() for tok in tail.split(",")]
    return [tok for tok in tokens if MINT_SLUG_TOKEN_RE.match(tok)]


def _slugs_from_member_value(node):
    """Fallback extractor for the defensive "organic_topics_minted is itself a JSON member"
    shape: a plain list of slug strings, a list of {"slug": ...} objects, or a dict nesting
    either under a wrapper key ("slugs"/"topics"/"items"/"minted") or a direct "slug" scalar.
    Bare strings are only ever read as slugs when they appear as list elements -- never as an
    arbitrary dict value -- so an unrelated prose field can't be misread as a topic slug."""
    slugs = []
    if isinstance(node, list):
        for item in node:
            if isinstance(item, str):
                if item:
                    slugs.append(item)
            elif isinstance(item, dict):
                slug = item.get("slug")
                if isinstance(slug, str) and slug:
                    slugs.append(slug)
                else:
                    slugs.extend(_slugs_from_member_value(item))
    elif isinstance(node, dict):
        slug = node.get("slug")
        if isinstance(slug, str) and slug:
            slugs.append(slug)
        for key in ("slugs", "topics", "items", "minted"):
            if key in node:
                slugs.extend(_slugs_from_member_value(node[key]))
    return slugs


def _extract_minted_slugs(raw_text, tool_response):
    """Defensive end-to-end extraction: a cheap substring gate on the raw stdin text (does it say
    organic_topics_minted at all?), then a structured search scoped to tool_response only -- never
    tool_input, mirroring _envelope_candidates' scoping rationale so prose in a request body can't
    forge a mint warning. Answers {slug: the label of the KB it was minted in, "" for the default},
    in response order. Any parse failure anywhere, or a shape that doesn't resolve to anything,
    yields an empty dict -- never an exception."""
    if MINT_WARNING_CODE not in raw_text:
        return {}
    minted = {}
    try:
        for found in _find_mint_warnings(tool_response):
            if found["kind"] == "warning":
                slugs = _slugs_from_note(found["note"])
            else:
                slugs = _slugs_from_member_value(found["value"])
            for slug in slugs:
                minted.setdefault(slug, found["kb"])
    except Exception:
        return {}
    return minted


def _mint_message(slugs):
    plural = len(slugs) != 1
    # Addressed to whoever just published -- normally kb-scribe, in whose context this fires
    # (PostToolUse runs where the tool call was made), which is also the agent that can describe
    # a topic it just minted without another round trip to the primary. ONE call for all of them:
    # a support KB that mints nine integrations from a single case used to be asked for nine
    # publish_topic calls; the batch form is `topics: [{slug, description}, ...]`.
    return (
        "%s %s %s auto-minted without descriptions -- describe %s in this same pass with ONE "
        "publish_topic call, topics: [{slug, description}, ...], a real one-line description each "
        "so the vocabulary stays legible; advisory, once per topic per session."
        % (
            "topics" if plural else "topic",
            ", ".join(slugs),
            "were" if plural else "was",
            "them all" if plural else "it",
        )
    )


def _apply_mint_followup(server_key, sid, minted):
    """One locked read-modify-write: for every slug of `minted` (see _extract_minted_slugs) not
    already in this session's mintPrompted, add it there and to the undescribedTopics of the KB it
    was minted in. Returns just the newly-prompted slugs (order preserved) so the caller can build a
    message naming only what's new -- an empty list when every extracted slug was already prompted
    this session, meaning stay silent."""
    path = state_mod.state_path()
    fresh_slugs = []

    def mutate():
        state = state_mod.load(path)
        session = _touch_session(state, sid)
        prompted = session.get("mintPrompted")
        prompted = prompted if isinstance(prompted, list) else []
        prompted_set = set(s for s in prompted if isinstance(s, str))
        fresh = [s for s in minted if s not in prompted_set]
        if not fresh:
            return

        session["mintPrompted"] = prompted + fresh
        session["updatedAt"] = state_mod.now_iso()

        server = _touch_server(state, server_key)
        for slug in fresh:
            record = _touch_kb(server, _key_of(server, minted[slug]))
            undescribed = record.get("undescribedTopics")
            undescribed = undescribed if isinstance(undescribed, list) else []
            if slug not in undescribed:
                record["undescribedTopics"] = undescribed + [slug]

        state_mod.save(path, state_mod.finalize(state))
        fresh_slugs.extend(fresh)

    state_mod.with_lock(path, mutate)
    return fresh_slugs


def mint_followup(raw_text, payload):
    """Extension to the harvest pass: on the SAME invocation as harvest()/apply_effect() above,
    inspect the envelope for an organic_topics_minted warning and, for any slug this session
    hasn't been prompted about yet, record it and return one PostToolUse additionalContext string
    naming every new slug. Returns None when there is nothing new to prompt -- including: not a
    gitian call, no session id, no warning present, a parse failure, or every extracted slug
    already being in mintPrompted."""
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    sid = payload.get("session_id")

    if not _is_gitian_call(tool_name, tool_input):
        return None
    if not isinstance(sid, str) or not sid:
        return None
    # `organic_topics_minted` is a WRITE warning. _find_mint_warnings recurses into JSON-parsable
    # strings, so without this gate a `get` whose body QUOTES such a warning would emit the
    # follow-up and write the quoted slug into undescribedTopics.
    if not _is_publish_call(tool_name):
        return None

    minted = _extract_minted_slugs(raw_text, payload.get("tool_response"))
    if not minted:
        return None

    fresh = _apply_mint_followup(server_url.server_key(), sid, minted)
    if not fresh:
        return None
    return _mint_message(fresh)


def plugin_update_nudge(payload):
    """Second extension to the harvest pass: when this gitian response advertises a
    `plugin_latest` newer than the installed manifest, return the update nudge
    (plugin_update.nudge_for owns the comparison and the once-a-day bound). None otherwise --
    including a non-gitian call, a call made inside a subagent, an error envelope (never stamped)
    or a current install."""
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if not _is_gitian_call(payload.get("tool_name"), tool_input):
        return None
    # Inside a subagent the payload carries `agent_id`. Its context reaches nobody who can act on
    # "tell the user", so stay silent there -- harvest() has already cached the version, and the
    # next SessionStart delivers it to the primary.
    if payload.get("agent_id"):
        return None
    latest = plugin_update.latest_from_blocks(_decoded_blocks(payload.get("tool_response")))
    if latest is None:
        return None
    return plugin_update.nudge_for(latest)


def main():
    raw_text, payload = _parse_stdin()
    effect = harvest(raw_text, payload)
    apply_effect(effect)

    parts = []
    for build_context in (lambda: mint_followup(raw_text, payload), lambda: plugin_update_nudge(payload)):
        try:
            text = build_context()
        except Exception:
            text = None  # one nudge failing must not swallow the other
        if text:
            parts.append(text)
    context = "\n\n".join(parts)
    if context:
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": context,
                    }
                }
            )
        )
        sys.stdout.write("\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # fail-open: never a traceback, never a non-zero exit
    sys.exit(0)
