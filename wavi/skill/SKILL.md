# wavi — WhatsApp Web automation skill

Use the `wavi` CLI to manage WhatsApp Web sessions, capture message history,
send messages, and monitor chats from the terminal.

---

## ⚠️ READ THIS FIRST — the one rule that matters most

**A WhatsApp session that looks broken is almost never actually broken.**
The single most damaging mistake an agent can make with wavi is treating
"I don't see a connection" as a reason to force a new one, clear data, or
touch the browser directly. That is exactly how real sessions have been
destroyed before — repeatedly — and it is the failure mode this skill
exists to prevent.

**If a session looks disconnected, do this — nothing else:**

```bash
wavi status <session>
```

Then react to what it says:

| `wavi status` says | What it means | What you do |
|---|---|---|
| `daemon_running=True, authenticated=True` (or `wavi connect` prints "ya activa y autenticada") | Everything is fine | Just use it (`wavi get`, `wavi send`, etc.) |
| Daemon not running | Chrome isn't up right now | `wavi connect <session>` — **no flags**. This restarts Chrome on the *existing* profile and tries to restore the *existing* session. It does not touch or discard anything. |
| `qr_needed` after a plain `wavi connect <session>` (no `--new`) | Auth was genuinely lost (rare — see below) | **Stop. Tell the human. Do not try to "fix" it yourself.** Do not retry with `--new`. Do not touch the profile folder. Do not open the tab with a browser tool. Just report it and wait for a human to scan the QR via `wavi qr <session>`. |
| Chrome/WA feels frozen, throttled, or stuck mid-action | Needs a soft kick, not a rebuild | `wavi reload <session>` (see "Session safety" below) |

**Never do any of the following, ever, for any reason, even to "fix" a
session that looks dead:**

- Never pass `--new` to `wavi connect` unless the human explicitly asked
  you to link a **brand-new phone number** that has never used wavi
  before. `--new` is for onboarding a new account, not for recovering an
  existing one. (It no longer deletes the old profile outright — see
  ADR-009 below — but it still burns a fresh QR scan and creates
  confusion. Treat it as a one-way door that needs explicit human intent.)
- Never `rm -rf`, move, or edit anything under `data/sessions/<name>/`
  by hand.
- Never open the WhatsApp tab with a raw browser-automation tool
  (`mcp__claude-in-chrome__*`, Playwright, raw CDP, etc.) — not to look at
  it, not to click something, not to "just check." wavi's own CLI is the
  only supported way to touch that tab. See "Session safety" below for
  exactly why.
- Never call `Storage.clearDataForOrigin` or `Page.reload` against
  `https://web.whatsapp.com` under any circumstance.

**Why this is written so bluntly:** this exact pattern — someone seeing
"not connected" and reaching for a destructive fix instead of a safe
`wavi connect`/`wavi reload` — has broken production sessions multiple
times in the past (see ADR-009). One of those incidents also traced back
to an agent running a **stale pipx install** of wavi that still had the
old destructive `--new` behavior. If a session breaks again after
everything above was followed correctly, the first thing to check is
whether the installed wavi is current:

```bash
pipx list | grep wavi-lib     # compare against pyproject.toml's version in the repo
pipx upgrade wavi-lib         # if stale
```

---

## Which account am I talking to? (read before any `get`/`send`)

wavi can hold multiple WhatsApp accounts side by side, each identified by
a session name or alias (phone number folder, or a friendly alias like
`pulpo-bot`).

- **If the human just says "the conversation", "my messages", "check
  WhatsApp" — with no account named — they mean the `default` session.**
  Do not ask which account; do not guess a different one. Use `default`
  (or simply omit the `[session]` argument — every command defaults to
  `default` on its own).
- **The moment more than one account is in play, be explicit.** Name the
  session/alias in every command and in your own output back to the
  human, so it's never ambiguous which WhatsApp number a message came
  from or was sent to. Don't silently fall back to `default` once the
  conversation has established a specific account.
- Current aliases are not fixed — always check what actually exists
  rather than assuming:

  ```bash
  wavi alias list
  ```

- To add a friendly name for a non-default number:

  ```bash
  wavi alias set pulpo-bot 5491155612767
  wavi alias set mateo 5491122608221
  wavi alias remove pulpo-bot
  ```

  All commands accept an alias wherever a session argument is expected.

---

## Session lifecycle

```bash
wavi connect [session]    # start Chrome daemon, wait for auth (safe — never destroys existing session)
wavi qr      [session]    # self-contained: opens a local web page, "Buscar QR"
                           # button starts the daemon if needed and shows a
                           # QR that never goes stale (never a separate step)
wavi status  [session]    # check: daemon alive? session authenticated?
wavi reload  [session]    # safely reload WA when throttled or unresponsive
wavi stop    [session]    # graceful shutdown (about:blank flush → SIGTERM)
wavi events  [session]    # session lifecycle log — connects, QR, archives
```

QR scanning is never done inline by `connect` — run `wavi qr <session>` (or
pass `--open` to `connect` to launch it automatically). It never shows a
stale screenshot: press the button again anytime for a fresh QR.

## Capture & monitor

```bash
wavi get [session] "Contact Name" --newest    # what's new since the last capture — the usual call
wavi get [session] "Contact Name" --from 2026-12-10  # everything since a date
wavi get [session] "Contact Name"             # WHOLE history: slow (10+ min on a long group)
wavi get [session] "Contact Name" --grow --max-iter 20  # page through long chats
wavi check-updates [session]                  # diff sidebar vs last snapshot
wavi list-contacts [session]                  # list all contacts
wavi members [session] <group>                # group participants: name + phone (--no-numbers = fast, --json-out)
```

**Pick the narrowest `get`.** "Read the latest", "what did they say", "anything
new" → `--newest` (or `--from` a recent date if there is no capture yet). A bare
`wavi get` scrolls the entire chat and replaces the previous capture: use it
only when the whole history is really the point. Piping it to `| tail` does
not make it shorter — it still walks everything.

`wavi get`/`check-updates` read text via OCR over screenshots of the chat
(voice notes are downloaded and transcribed). Photos, videos and documents
are not part of `get` — use `wavi media` for those.

### Where captures are saved

Never in your current directory. Default: `<wavi output dir>/<session>/<contact>/`
— the wavi repo's `output/` on a dev install, `~/.local/share/wavi/output/`
otherwise, or `$WAVI_OUTPUT_DIR`. `wavi get` prints the exact path when it
finishes. Captures copy chat text verbatim (credentials included) — don't
copy them into other repos.

### Reading a capture — `history_bubbles.json` fields

One object per message. Use these exact keys — don't guess names:

| Key | Present | Meaning |
|---|---|---|
| `id` | always | 1 = newest message overall |
| `sender` | always | `"me"` or `"other"` |
| `msg_type` | always | `"text"`, `"audio"`, `"file"`, `"media"` |
| `timestamp` | always (may be null) | `YYYY-MM-DDTHH:MM` or bare `HH:MM` |
| `text` | always | OCR of the bubble. For an audio it's just the player (duration), **not** what was said |
| `transcript` | audios that were transcribed | **What the voice note says.** The key is `transcript` — not `transcription`, not `text` |
| `audio_path` | audios that were downloaded | path to the `.ogg` |
| `date_inferred` | when `true` | no day separator governed the bubble on its screen; the day was taken from its neighbours |

Absent key ≠ empty: before concluding "the audios weren't transcribed",
check `transcript` on bubbles with `msg_type == "audio"`. An audio with
neither `transcript` nor `audio_path` was never downloaded (or isn't really
an audio). `wavi get` also prints each audio's transcript in its listing and
a closing line `N audio(s), M transcripto(s) — …` — trust that count.

## Media — photos, videos and documents (full files)

```bash
wavi media [session] "Contact Name"                                  # photos + videos + documents
wavi media [session] "Contact Name" --type video --from 2026-10-08   # videos since a date
wavi media [session] "Contact Name" --type document --from 2026-10-21  # zip/xlsx/pdf… since a date
wavi media [session] "Contact Name" --limit 5 --json-out
```

Walks the chat's media viewer newest → oldest and saves the original files
(not thumbnails) to `<output>/<session>/<contact>/media/` as
`<date>_<time>_<sender>_<hash>.<ext>`, plus `media.json` (sender, timestamp,
bytes, sha1). Documents keep their original name:
`<date>_<time>_<sender>_<file name>`; big ones (hundreds of MB) are written by
Chrome straight to disk. Re-runs skip files already downloaded. Typical follow-up:
`ffmpeg -ss 10 -i video.mp4 -frames:v 1 frame.jpg` for stills, or extract the
audio track to transcribe it.

## Send

```bash
wavi send [session] "Contact Name" "message text"
```

### How to write the message — one idea per line

**General rule for every message you write: one concept per line, never a
running block of text.** It also applies to `wavi reply`, `wavi edit` and the
caption of an `--attach`. If the human dictated the exact wording, keep their
words and only break the lines.

Bad — greeting, diagnosis and instructions in one paragraph:

```
Joel, LAS quedó bien instalado, pero falta abrir tu agente System, así que abrí una PowerShell nueva y pegá lo que te mando abajo.
```

Good:

```
Joel, LAS quedó bien instalado.
Falta abrir tu agente System.
Abrí una PowerShell nueva.
Pegá lo que te mando abajo.
```

Pass the line breaks as real ones, inside the quotes:

```bash
wavi send [session] "Joel" 'Joel, LAS quedó bien instalado.
Falta abrir tu agente System.
Abrí una PowerShell nueva.
Pegá lo que te mando abajo.'

wavi send [session] "Joel" $'Primera línea.\nSegunda línea.'   # same, on one line (bash/zsh)
```

It goes out as ONE message with its line breaks (wavi presses Shift+Enter
between lines and Enter only at the end). Don't write `"uno\ndos"` in plain
quotes: the shell passes a literal backslash-n and that is what gets sent.
Text with apostrophes, quotes or `$`: use a quoted heredoc, nothing in it is
expanded:

```bash
MSG=$(cat <<'EOF'
It's ready.
It costs $20.
EOF
)
wavi send [session] "Joel" "$MSG"
```

### Attachments

```bash
wavi send [session] "Contact Name" "caption (optional)" --attach deck.pptx --attach notes.pdf
```

`--attach` (repeatable) sends files — PDF, PPT, any document, also images —
pasted into the chat the way Cmd+V does; MESSAGE becomes the caption of the
first file and may be omitted. Same guards as text (draft, focus, caption
verified before Enter); any failure discards WA's preview, so nothing goes
out half-done. `send` returns only once WA has finished uploading (the clock
tick on the message is gone) — several MB take a few seconds.

`--screenshot-out` only saves a screenshot *after* sending for confirmation;
it does not attach anything to the message.

`send` refuses rather than send something wrong: it fails if the chat already
has a draft in the compose box, if the box never takes focus, or if the typed
text doesn't match the message (lost/extra characters) after one retry.
Numbered/bulleted lists are typed once (WA auto-continues them; wavi doesn't
duplicate "2. 2.").

### Mentions in groups

In a group, `@Name` at a word start becomes a real WhatsApp mention when
Name is a participant: wavi types `@` + the first word, picks the matching
row in WA's popup and keeps typing after the name. `@Vito` expands to
"Vito Bagni" if only one Vito is there; `@Matias Becerro` picks that one even
with another Matias present, and `@Javier Villalba` finds "Ing. Javier Villalba ⁕"
(titles and symbols in the saved name don't count); a bare `@Matias` with two Matias is ambiguous
and stays plain text (popup closed, Enter still sends). Unknown names and
emails (`jose@gmail.com`) are typed literally. `--no-mentions` turns it off.
The verification tolerates the expansion (the box shows the full name).

## Numbers not in your contacts — open or save them

```bash
wavi open [session] "+54 9 11 5126-1789"                 # open the chat, send nothing
wavi send [session] "+54 9 11 5126-1789" "hola"          # works even with no chat/contact yet
wavi add-contact [session] "+54 9 11 5126-1789" RENAPER  # save it as a contact (WhatsApp only)
wavi add-contact [session] "+598 99 123 456" Ana --last-name Pérez --sync --open
```

When WA's search finds nothing for a phone number, wavi opens the chat via
`web.whatsapp.com/send?phone=<digits>` — a full page load done the safe way
(about:blank first, never Page.reload), never with pre-typed text.
`add-contact` fills WA's *Nuevo contacto* form (country from the `+code`) and
refuses to save unless WA says the number is on WhatsApp. `--sync` also puts
it in the phone's address book; without it the contact lives in WhatsApp only.

## React to a message (👍 instead of a reply)

```bash
wavi react [session] "DATA LAKE - Técnico" --last "👍"          # last message of the chat
wavi react [session] "Familia" "❤️" --last --from Mamá          # Mamá's last message
wavi react [session] "Juan" "🙏" --match "te mandé el archivo"  # by text (+ --from / --index)
wavi react [session] "Juan" fuego --last                        # a word: WA's reaction search
wavi react [session] "Juan" --last --remove                     # take my reaction off
```

👍 ❤️ 😂 😮 😢 🙏 are one click; any other emoji is looked up in the full
picker. If that emoji is already on the message wavi touches nothing (if it's
yours, a second click would REMOVE it) and says so. `--remove` only removes a
reaction that is provably yours — one of the six quick ones. Exit 2 = done but
not confirmed on screen.

## A draft blocks the send

`wavi send` refuses when the chat's compose box already holds text (it would
be glued to the message) and prints that draft. The daemon is headless, so
nobody can clear it by hand — use:

```bash
wavi draft show [session] "Contact Name"     # print what is in the box
wavi draft clear [session] "Contact Name"    # empty it (prints what it discarded)
wavi send [session] "Contact Name" "text" --discard-draft   # print + empty + send
```

Clearing is select-all + Delete inside the focused box — no reload, no storage.

## Edit a sent message (within 15 minutes)

```bash
wavi edit [session] "Contact Name" "atías, ya vi" "Matías, ya vi" --fragment   # replace just that part
wavi edit [session] "Contact Name" "a las 5" "Nos vemos a las 6 en la oficina" # replace the whole text
```

New text: one idea per line, same rule and same quoting as in **Send**.

MATCH must identify exactly one of **your own** messages on screen
(accent/case-insensitive; wavi scrolls up a few screens if it isn't visible, and opens
long messages WhatsApp cuts with "… Leer más", so a fragment past the cut works too). It fails without touching anything when nothing
matches, when several match (they're listed — use a longer fragment), or when
the message is older than WhatsApp's 15-minute edit window. The editor is
retyped as plain text: an `@Name` in the new text is not turned into a mention. Exit code 2 means
the edit was saved but the new text couldn't be confirmed in the chat.

## Reply to (quote) a message

```bash
wavi reply [session] "Contact Name" "subí el video" "Gracias, ya lo veo"
wavi reply [session] "Group" "a qué hora" "A las 9" --from "Mamá"   # only that sender's messages
wavi reply [session] "Group" "video" "Este" --index 2               # 2nd of several matches, oldest first
```

Reply text: one idea per line, same rule and same quoting as in **Send**.

MATCH must identify exactly one message, yours or anyone's
(accent/case-insensitive). The message is found **by vision** — OCR of the
chat, the quote's coloured bar, the sender's coloured name — and wavi scrolls
up to 4 screens looking for it; expect ~20–40 s. Text inside a quote doesn't
count as a match, only a message's own body. Several matches are listed, numbered — narrow with
`--from` or pick with `--index N`. Nothing is sent unless WhatsApp's quote
panel shows that message; a failed reply leaves no quote behind. The text goes
through the same guards as `wavi send`. Exit code 2 means it was sent but the
quote couldn't be confirmed in the chat.

## Contact resolution — never guesses when a name is ambiguous

`wavi get` and `wavi send` resolve CONTACT through WhatsApp's own search
before doing anything else:

1. Search for the name. If nothing matches, refresh the contact list (opens
   "New chat" once to force WA to sync) and search again — covers a
   freshly-linked session whose chat list is still syncing from the phone.
2. If still nothing matches, fail loudly with an error (never silently
   proceeds against the wrong screen).
3. If more than one distinct match exists (same display name can belong to
   an existing chat AND unrelated saved/unsaved contacts), it prints every
   candidate with whatever distinguishes them (last message preview, phone
   number, status text) and prompts interactively for a choice.
4. Without a TTY to ask (scripts, the HTTP API), it refuses instead of
   guessing — the error lists the candidates so you can be more specific
   (e.g. include the phone number).
5. Once resolved, it prints "Contacto confirmado: <name> — <detail>" and
   *verifies* the chat actually opened before capturing/sending anything.

See docs/adr/ADR-010-contact-disambiguation.md.

## Skill install / update

```bash
wavi install-skill   # copies SKILL.md to ~/.claude/skills/wavi/SKILL.md
```

Run this after `pipx upgrade wavi-lib` to pick up any updates. Restart
Claude Code once after installing.

---

## Session safety — the mechanics behind the rules above

> **NEVER call `Page.reload` or `Storage.clearDataForOrigin` on a WhatsApp tab via raw CDP.**
> Both operations destroy the session and force a full QR re-scan.

### Why

WhatsApp Web keeps its auth state in IndexedDB (LevelDB on disk). When Chrome
is running, WA has in-flight write transactions open at all times. Interrupting
the page mid-transaction corrupts the database — Chrome will report
"error en la base de datos de tu navegador" and show the QR screen.

`Storage.clearDataForOrigin` is even worse: it deletes the auth tokens entirely,
making the session irrecoverable without a new QR scan, and risks triggering
WA's device-linking rate limiter if attempted multiple times.

This is also why raw browser-automation tools are off-limits for the WA tab
(see the rule at the top): they operate at the CDP level and have no
knowledge of wavi's safe lifecycle — a well-intentioned `page.reload()` or
"let me just look at the DOM" from a generic browser tool is indistinguishable,
from WhatsApp's perspective, from the corruption case above.

### The safe cycle

If WA becomes unresponsive, V8-throttled, or stuck:

```bash
# Option A — soft reload (keeps Chrome running, ~15 seconds)
wavi reload <session>
# → session=restored   Chrome is fine
# → session=qr_needed  auth was lost, need QR — tell the human, don't retry with --new
# → session=timeout    WA didn't load — try option B

# Option B — full restart (stops Chrome, starts fresh, ~30 seconds)
wavi stop <session>
wavi connect <session>
```

Neither of these ever deletes or overwrites the existing profile. `--new`
is the only flag that starts a fresh authentication, and even it now
archives (never deletes) whatever was there before — see ADR-009.

### Historical incidents (why the rules exist)

- **2026-07-01** — an external tool (Pulpo) called `Page.reload` directly
  on the WA tab via CDP, which corrupted IndexedDB; the follow-up attempt
  to fix the resulting DB error with `Storage.clearDataForOrigin` wiped
  the auth tokens entirely. Root cause: external tools touching the tab
  directly instead of going through wavi's safe lifecycle.
- **Before 2026-08-18 (ADR-009)** — `wavi connect --new`, when it detected
  the newly-scanned number already had an existing profile, ran
  `shutil.rmtree()` on the old profile before renaming the new one into
  place — an unrecoverable delete, with no backup and no confirmation.
  This happened more than once. Fixed in v0.3.0: the old profile is now
  archived (`<number>_archived_<timestamp>`) instead of deleted.
- **2026-09 (~19-day gap)** — the `default` session went from
  authenticated to `qr_needed` with zero corresponding log entries,
  traced to the pipx-installed `wavi` binary being stuck on **v0.2.6** —
  a version that predates the ADR-009 fix above. Some caller invoked
  `--new` against a session that looked disconnected, and the stale
  binary still had the old destructive delete-then-rename behavior.
  Lesson: an out-of-date local install silently reintroduces fixed bugs.
  Always verify `pipx list | grep wavi-lib` matches the repo's current
  version before trusting that a known issue is actually fixed on this
  machine.

### Contract for external agents (Pulpo, scripts, etc.)

- **Never** send CDP commands directly to the WhatsApp tab.
- **Never** call `Page.reload`, `Page.navigate`, or any Storage API on `https://web.whatsapp.com`.
- **Always** go through the wavi CLI or the wavi HTTP API (`wavi serve`).
- If WA is throttled → call `wavi reload <session>` and wait for `session=restored`.
- If `wavi reload` or `wavi connect` (without `--new`) returns `qr_needed` →
  alert the human; do not attempt to fix it programmatically, and above all
  do not fall back to `--new` as an automatic recovery step.
- Never default a missing/empty session name to `"default"` and then pass
  `new=True`/`--new` — that combination is exactly how a real account has
  been put at risk before. If a session name is required and none was
  given, fail loudly and ask, rather than silently assuming `default` and
  forcing a fresh link.

---

## HTTP API (optional)

```bash
wavi serve                  # start JSON API on 127.0.0.1:8900
# docs at http://127.0.0.1:8900/docs
```

All CLI operations are available as HTTP endpoints. The API is the correct
interface for external agents — it enforces the safe session lifecycle
automatically.

---

## Debugging

```bash
wavi bubbles /path/to/screenshot.png --debug   # run vision pipeline locally
WAVI_SESSIONS_DIR=/path/to/sessions wavi status <session>  # override sessions dir
```

Set `WAVI_SESSIONS_DIR` when running from outside the repo (e.g. pipx installs).
