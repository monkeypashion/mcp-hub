# Seat control + live view — one design (console card #144)

**Status: PHASE 1 BUILT (console card #152, approved 2026-08-23), HELD — not
yet deployed, so none of it is reachable on the live hub. Phase 2 is design
only.**

What exists as of 2026-08-23, all uncommitted in the working tree:

| Leg | Where | Tests |
|-----|-------|-------|
| `actions` / `watch` / `view` routes + tables | `api_v1.py` | `test_seat_control_plane.py` (28) |
| `realize_seat_action` — the keystroke half | `edge.py` | `test_seat_control_edge.py` (15) |
| `seat_control_pass` — polling + streaming | `edge.py` | `test_seat_control_edge.py` (7) |

Not built: the **console UI**, which is squad-proxy's surface, and everything
under *Phase 2* below.

⚠️ The API is inert until the hub deploys. A console calling these routes
against the live hub today gets 404s — that is a missing deploy, not a
missing feature.

The console's Squads tab gains the cockpit's powers over a seat — watch it
work live, interrupt it, send it a prompt, answer its dialogs, restart or
stop it — **without the console ever holding a shell or a key to any
machine**. The one idea, borrowed from the placements pattern that already
drives this fleet: **the console records INTENT; the machine that owns the
seat carries it out and reports what it OBSERVED.**

## Why not a remote shell

Every control here is tmux keystrokes or docker verbs on the seat's machine.
Giving the console a path that executes those directly would make the
console a shell multiplexer holding power over every machine — one
compromised console away from the fleet. Intent records invert that: the
console can only *ask*, each machine's own edge (authenticated by its own
machine token) *acts*, and the record carries what actually happened. The
console's writes are operator-token gated, same as every /api/v1 mutation.

## Control leg — seat actions as records

New surface: `POST /api/v1/seats/<identity>/actions` (operator token).

```json
{ "kind": "interrupt | prompt | answer | restart | stop",
  "args": { "text": "...", "mode": "resume|fresh", "answer": "yes|no|always" } }
```

One row per action: `id, seat, kind, args, requested_at, requested_by,
status (pending | done | failed | refused | expired), observed (json),
pane_after (text)`.

- **The edge realizes actions** for seats placed on its machine, on the same
  timer + doorbell that realize placements (~1s with the doorbell): interrupt
  = Escape to the seat's tmux; prompt = literal text + Enter; stop/restart =
  the placement verbs it already owns (restart "fresh" = container cycle;
  restart "resume" = cycle + `--continue`, which the seat image must be
  taught — noted as the one image change this design needs).
- **`answer` is fail-closed, exactly like the cockpit**: the edge parses the
  visible dialog options from a pane capture first, and REFUSES with the
  pane text when it cannot read a dialog — a blind keypress wearing the
  word "answer" is the guests-menu lesson and it is not negotiable.
- **Every outcome carries a pane capture** (`pane_after`), so the console
  shows what the seat looked like after the action — observed, not assumed.
- **Intent expires.** A pending action older than its TTL (default 120s)
  goes `expired` and never fires: an interrupt written during a stall must
  not land minutes later in the middle of healthy work. Stale intent is a
  new hazard class this design refuses up front.
- **One pending action per seat, and one pending hold or release** (upsert
  semantics): mashing the button re-states, never queues five interrupts. A
  prompt or an interrupt never replaces a waiting hold, nor a hold a prompt:
  whether a lane may work and what is typed into it are two questions.
- **A late report cannot bring a hold back.** Once a hold or release was
  replaced, lapsed or settled, a report on it changes nothing and is answered
  with what the action is. A late report on typed keys is still recorded.
- **The list is the 50 newest actions**, plus anything still pending and the
  hold or release that decides now, however far back those are.

### Pane in use, and the injections ledger

- **The edge does not type into a pane someone is using.** Before a prompt
  or an interrupt it asks tmux (`list-clients`, `#{client_activity}`) and
  refuses when a client was active inside `SEAT_IN_USE_SECONDS` (600, the
  same window as squad's `SQUAD_IN_USE_SECONDS`), naming the client's tty —
  "pane in use" sends the operator looking; `/dev/pts/9` tells them which
  of their own windows. The probe **fails open** (an unreadable answer is not
  "in use"); the pane capture after it is still the fail-closed gate.
- **Every keystroke the edge is about to send is ledgered first**
  (`edge._ledger_note` → `injections.record`, door `edge_prompt` /
  `edge_interrupt`, lane = the tmux session). A refusal writes nothing.

### Holds carry a KIND and an OWNER (bar 59)

`hold` / `release` are control-plane records (no keystroke). A hold's
`args.kind` is a closed set — `brake` | `hibernation` — or absent; an unknown
kind is refused by name. **No kind = not exempt**: the lane hard-stops
anything that is not exactly `hibernation`, and the edge mirror carries both
fields verbatim, never defaulted.

- A kinded hold needs `args.owner` (400 without one).
- `MCP_HUB_HIBERNATION_EXEMPT` (comma-separated, read once at hub start):
  hibernating a listed seat is 409; while any listed name matches no seat,
  **every** hibernation is refused (500, naming it). Brakes are unaffected.
- A release that names an `owner` is refused (409) while a LIVE hold
  (`done`, unexpired) belongs to someone else. A release with no owner is
  the by-hand override. A pending or expired hold scopes nothing.

`mcp-hub hibernate --thread <id>` is the scanner that places hibernations:
it asks the console (`GET /threads/<id>/hibernation-candidates`) every pass,
holds each candidate for 12h as a fresh entry (never an expiry bump), and
releases only its own live holds on lanes no longer listed, copying the
console's `left_out[].why` verbatim as the cause (or `cause_source:
unrecorded`). An unreadable answer, or any row without a `lane`, does
nothing at all — releases included. **Report-only unless `--arm`**; ships
unarmed.

## Watch leg — the live view

`POST /api/v1/seats/<identity>/watch` (operator token) declares a viewer,
with the open-now pattern's 180s window: while any viewer is declared, the
seat's edge streams pane captures (`tmux capture-pane`, ~2s cadence) to
`POST /api/v1/seats/<identity>/view`; the console reads
`GET /api/v1/seats/<identity>/view` (long-poll/SSE relay from the hub).

- **View-on-demand, never always-on**: no viewer declared → the edge sends
  nothing. A fleet permanently streaming every pane is cost and exposure
  with no reader.
- **The pane is the view** — the same text I read when the operator asked
  "is it stuck": current step, tool calls, subagent activity, dialogs. No
  transcript parsing, no new instrumentation in the seat; what the cockpit
  operator sees is what the console operator sees.
- Pane text can contain anything the seat printed. It is shown to the
  operator (who already owns everything the seat does) — but it is stored
  ring-buffer-only (latest N captures), never as a durable transcript: the
  memory volume already owns durable history.

## Phasing (the operator's "not all straight away")

1. **Phase 1: watch + prompt + interrupt** — the three the operator reached
   for today, and the smallest honest loop (see it stuck → nudge it → see
   the result). ✅ **BUILT 2026-08-23.** Three things the build settled that
   the design had left implicit, each mutation-proven:
   - **A prompt is typed with tmux's literal flag, and Enter is a SEPARATE
     send.** `send-keys "<text>" Enter` in one call makes tmux read the
     literal as a KEY NAME whenever it matches one — a prompt whose text is
     "Enter" or "C-c" would be executed as that key rather than typed.
   - **Interrupt sends Escape alone.** Escape-then-Enter would interrupt and
     then submit whatever was left in the box: a different act than the one
     asked for.
   - **The verb set is enforced at BOTH ends.** The hub refusing to *write*
     an unknown verb and the edge refusing to *execute* one are different
     guarantees; with only the first, one compromised writer becomes one
     executed keystroke.

   The seat-control leg is also **isolated from the placement reconcile and
   from other seats** — a wedged pane costs that seat its action and nothing
   else. Same reason `mcp-hub-edge` is its own systemd unit rather than part
   of `squad-heal`: a `oneshot` that fails takes its whole ExecStart chain
   with it.
2. **Phase 2: answer** (needs the fail-closed dialog parser ported from the
   cockpit) **+ restart resume/fresh** (needs the seat image's `--continue`
   leg). Stop needs nothing — it already exists as a placement verb the
   console routes today.

## What this deliberately does not do

- No arbitrary keystroke pass-through, no shell, no exec API — the verb set
  is closed, each verb individually reviewable.
- No cockpit replacement: the cockpit stays the on-machine surface; this is
  the same *vocabulary* reaching the console through records.
- No agent-writable surface: seats cannot write actions at each other;
  operator token only, same stance as feature-set registration.
