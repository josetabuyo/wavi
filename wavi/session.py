"""
WASession — Playwright session for WhatsApp Web via CDP.

Architecture: Chrome runs as a long-lived daemon (started by 'wavi connect').
Playwright connects/disconnects for each operation but NEVER kills Chrome.
Killing Chrome mid-session corrupts the WA IndexedDB and invalidates the session.

Shutdown is only done via stop_daemon(), which navigates to about:blank first
to let WA flush its state before SIGTERM.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import re
import subprocess
from pathlib import Path

WA_URL      = "https://web.whatsapp.com/"
REAL_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
CDP_PORT    = 9222
PID_FILE    = "chrome_daemon.pid"
PORT_FILE   = "chrome_daemon.port"
# Successive waits for a live daemon's CDP before giving up (never killing it).
CDP_CONNECT_TIMEOUTS_MS = (5_000, 15_000, 30_000)

# Viewport size for headless daemon. Width=1280 is the calibrated base for the
# sidebar crop formula (vision.py: sidebar_x = w * SIDEBAR_PX/1280).
# Height=1920 maximises messages captured per screenshot without resize events.
WINDOW_W = 1280
WINDOW_H = 1920

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/148.0.0.0 Safari/537.36"
)

# ── JavaScript ────────────────────────────────────────────────────────────────

_BLOB_INIT_SCRIPT = """
(function() {
    if (window.__wavi_installed) return;
    window.__wavi_installed = true;
    window.__wavi_blobs = [];
    window.__wavi_seen  = new Set();

    function _capture(url) {
        if (!url || !url.startsWith('blob:')) return;
        if (window.__wavi_seen.has(url)) return;
        window.__wavi_seen.add(url);
        window.__wavi_blobs.push({ url, ts: Date.now() });
    }

    const origDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'src');
    Object.defineProperty(HTMLMediaElement.prototype, 'src', {
        set(url) { _capture(url); if (origDesc && origDesc.set) origDesc.set.call(this, url); },
        get() { return origDesc && origDesc.get ? origDesc.get.call(this) : undefined; },
        configurable: true,
    });

    const origPlay = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function() {
        const url = origDesc && origDesc.get ? origDesc.get.call(this) : this.getAttribute('src');
        _capture(url);
        return origPlay.call(this);
    };

    const origCreate = URL.createObjectURL.bind(URL);
    URL.createObjectURL = function(obj) {
        const url = origCreate(obj);
        _capture(url);
        return url;
    };

})();
"""

# ── DOM scraping inventory ────────────────────────────────────────────────────
#
# All JS constants below query the WhatsApp Web DOM directly.  They are fast
# and reliable as long as WA's internal selectors stay stable.  When any of
# them starts returning wrong/empty results after a WA update, the selector
# listed in the table is the first thing to check.  Each entry also notes
# the vision-based fallback to implement if the DOM approach breaks for good.
#
# Constant                    | Key selector / signal            | Vision fallback
# ----------------------------|----------------------------------|----------------------------------
# _FETCH_BLOB_JS              | browser Fetch API (stable)       | N/A — pure browser API
# _DRAIN_JS                   | window.__wavi_blobs (injected)   | N/A — wavi-owned global
# _CLICK_SCROLL_BOTTOM_BTN_JS | position heuristic in #main      | find round button near bottom-right of chat panel
# _CHAT_SCROLL_JS             | conversation-panel-messages      | N/A — scroll state only
# _SCROLL_UP/DOWN_JS          | conversation-panel-messages      | N/A — scroll control only
# _GET_VISIBLE_MSG_IDS_JS     | [data-id] on message rows        | OCR fallback already used in runner.get()
# _FIND_COMPOSE_INPUT_JS      | footer [contenteditable="true"]  | locate text box by position (bottom of #main)
# _CHECK_COMPOSE_EMPTY_JS     | same as above                    | screenshot → check if compose area is blank
# _CLICK_SEND_BTN_JS          | span[data-icon="send"]           | locate arrow icon via vision near bottom-right
# _OPEN_NEW_CHAT_JS           | span[data-icon="new-chat-outline"]| locate pencil/compose icon in left sidebar
# _EXTRACT_CONTACTS_JS        | [role="listitem"] > [role="gridcell"] | OCR the "Nuevo chat" panel contact list
# _CLOSE_NEW_CHAT_JS          | span[data-icon="back-refreshed"] | locate back-arrow icon via vision in panel header
# _CLEAR_SIDEBAR_SEARCH_JS    | span[data-icon="search-back-btn"]| locate back-arrow at left of sidebar search bar
#                             |   or [data-testid="back"] in     |   via vision; or click search bar + Escape
#                             |   #side/#pane-side; fallback:    |
#                             |   clear input via React setter   |
# _CONTACTS_SCROLL_STATE_JS   | computed overflow on listitem parent | N/A — scroll state only
# _SCROLL_CONTACTS_DOWN_JS    | same as above                    | N/A — scroll control only
# _EXTRACT_VISIBLE_CONTACTS_JS| [role="listitem"] > [role="gridcell"] | OCR visible contact names
# _EXTRACT_SIDEBAR_UPDATES_JS | cell-frame-container cells;      | OCR sidebar: parse name + last-message +
#                             |   name via span[title],          |   timestamp per row; detect tick icon
#                             |   direction via msg-* tick icons |   via vision for inbound/outbound
# _CHAT_MESSAGES_JS           | #main [data-id] rows; own = tick | ✅ vision.read_message_bubbles() picks
#                             |   aria-label; quoted-message     |   the message; DOM only as fallback and
#                             |                                  |   for the post-send/edit re-read check
# _OPEN_MSG_MENU_JS           | aria-label "Opciones del mensaje"| ✅ right-click on the bubble (fallback)
# _CLICK_MENU_ITEM_JS         | [role=menuitem] by label         | ✅ vision.find_menu_item() OCR (fallback)
# _REPLY_PREVIEW_JS           | #main footer minus the editor    | read-only cross-check of the quote
#
# ─────────────────────────────────────────────────────────────────────────────

_FETCH_BLOB_JS = """
async (blobUrl) => {
    try {
        const r = await fetch(blobUrl);
        const buf = new Uint8Array(await r.arrayBuffer());
        let s = '';
        const CHUNK = 8192;
        for (let i = 0; i < buf.length; i += CHUNK)
            s += String.fromCharCode(...buf.subarray(i, i + CHUNK));
        return btoa(s);
    } catch(e) { return null; }
}
"""

_DRAIN_JS = """
() => {
    const items = window.__wavi_blobs || [];
    window.__wavi_blobs = [];
    return items;
}
"""

_CLICK_SCROLL_BOTTOM_BTN_JS = """
() => {
    // WA shows a floating "scroll to bottom" button when not at the bottom of the chat.
    // Find it by position: it sits in the lower-right corner of the message panel.
    const panelSels = [
        '[data-testid="conversation-panel-messages"]',
        '#main div[role="region"]',
        '#main .copyable-area'
    ];
    let panel = null;
    for (const s of panelSels) {
        panel = document.querySelector(s);
        if (panel) break;
    }
    if (!panel) return false;

    const pr = panel.getBoundingClientRect();
    const buttons = document.querySelectorAll('#main button');
    for (const btn of buttons) {
        const br = btn.getBoundingClientRect();
        // Button must be visible, inside the right half of the panel, near its bottom edge
        if (br.width > 0 && br.height > 0
                && br.left > pr.left + pr.width * 0.5
                && br.bottom > pr.bottom - 120
                && br.bottom < pr.bottom + 20) {
            btn.click();
            return true;
        }
    }
    return false;
}
"""

_CHAT_SCROLL_JS = """
() => {
    // Primary selector: always return its state even when not scrollable so the
    // caller can detect scrollTop≈0 and stop gracefully instead of treating a
    // short (single-message) chat as "panel not found".
    const primary = document.querySelector('[data-testid="conversation-panel-messages"]');
    if (primary)
        return { scrollTop: primary.scrollTop, scrollHeight: primary.scrollHeight, clientHeight: primary.clientHeight };
    // Fallback selectors: require scrollability to avoid matching unrelated containers.
    for (const s of ['#main div[role="region"]', '#main .copyable-area']) {
        const el = document.querySelector(s);
        if (el && el.scrollHeight > el.clientHeight)
            return { scrollTop: el.scrollTop, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
    }
    return null;
}
"""

_SCROLL_UP_JS = """
(pixels) => {
    const selectors = [
        '[data-testid="conversation-panel-messages"]',
        '#main div[role="region"]',
        '#main .copyable-area'
    ];
    for (const s of selectors) {
        const el = document.querySelector(s);
        if (el && el.scrollHeight > el.clientHeight) {
            el.scrollTop -= pixels;
            return el.scrollTop;
        }
    }
    return null;
}
"""

_SIDE_DRAWER_OPEN_JS = """
() => {
    for (const s of ['[data-testid="chat-info-drawer"]', '[data-testid="drawer-right"]']) {
        for (const el of document.querySelectorAll(s)) {
            const r = el.getBoundingClientRect();
            if (r.width > 50 && r.height > 50) return true;
        }
    }
    return false;
}
"""

_SCROLL_DOWN_JS = """
(pixels) => {
    const selectors = [
        '[data-testid="conversation-panel-messages"]',
        '#main div[role="region"]',
        '#main .copyable-area'
    ];
    for (const s of selectors) {
        const el = document.querySelector(s);
        if (el && el.scrollHeight > el.clientHeight) {
            el.scrollTop += pixels;
            return el.scrollTop;
        }
    }
    return null;
}
"""

_GET_VISIBLE_MSG_IDS_JS = """
() => {
    const root = document.querySelector(
        '[data-testid="conversation-panel-messages"]'
    ) || document.querySelector('#main') || document;
    const vh = window.innerHeight;
    return [...root.querySelectorAll('[data-id]')]
        .map(r => {
            const rect = r.getBoundingClientRect();
            return { id: r.getAttribute('data-id'), vy: (rect.top + rect.bottom) / 2 };
        })
        .filter(r => r.vy > 0 && r.vy < vh);
}
"""

_FIND_COMPOSE_INPUT_JS = """
() => {
    const sels = [
        'footer [contenteditable="true"]',
        '#main footer [contenteditable="true"]',
        '[data-tab][contenteditable="true"]',
        '[data-testid="conversation-compose-box-input"]',
    ];
    for (const s of sels) {
        const el = document.querySelector(s);
        if (el) {
            const r = el.getBoundingClientRect();
            return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), found: true, selector: s };
        }
    }
    return { found: false };
}
"""

# Positive check before typing a search query: focus must sit in the
# sidebar's search input itself, not merely "outside the chat" — WA can move
# focus into the open chat's compose box after the click (real case
# 2026-10-09 ~14:40: "DATA LAKE - Técnico" left as a draft in Gerencia, on a
# Chrome that had just started and was still settling).
# The chat-list filter pills above the sidebar ("Todos", "No leídos",
# "Favoritos", "Grupos") are role="tab" buttons; the first is "all". A
# filter left on (someone used WA by hand) narrows the SEARCH too: with
# "Favoritos" on, every chat outside favourites came back empty
# (2026-11-02). Returns where to click "Todos" when another filter is
# selected, else null. DOM bridge until the sidebar moves to vision.
_CHAT_FILTER_TO_RESET_JS = """
() => {
    const tabs = [...document.querySelectorAll('#side [role="tab"]')];
    if (!tabs.length) return null;
    const selected = tabs.find((t) => t.getAttribute('aria-selected') === 'true');
    const all = tabs.find((t) => t.id === 'label_item_0') || tabs[0];
    if (!selected || selected === all) return null;
    const r = all.getBoundingClientRect();
    return {
        x: Math.round(r.x + r.width / 2),
        y: Math.round(r.y + r.height / 2),
        was: (selected.innerText || '').trim().split('\\n')[0],
    };
}
"""

_FOCUS_IN_SEARCH_JS = """
() => {
    const a = document.activeElement;
    return !!(a && a.closest && a.closest('#side') && !a.closest('#main')
              && (a.tagName === 'INPUT' || a.isContentEditable));
}
"""

# Text of the compose box's last paragraph. After Shift+Enter inside a list
# WA's editor auto-continues it ("2. ", "• "), so typing the caller's own
# "2. dos" produced "2. 2. dos" (reported by DataLake 2026-10-04).
_LAST_COMPOSE_LINE_JS = """
() => {
    // The focused editor (compose box or the edit dialog), else the compose box.
    const a = document.activeElement;
    const ed = (a && a.closest && a.closest('[contenteditable="true"]'))
            || document.querySelector('footer [contenteditable="true"]');
    const ps = ed ? ed.querySelectorAll('p') : [];
    return ps.length ? ps[ps.length - 1].innerText : null;
}
"""

# Full compose text, one line per paragraph (empty paragraphs → "").
_COMPOSE_TEXT_JS = """
() => {
    const ps = document.querySelectorAll('footer [contenteditable="true"] p');
    if (!ps.length) return null;  // unknown editor DOM — can't verify
    return [...ps].map(p => p.innerText.replace(/\\n$/, '')).join('\\n');
}
"""

_COMPOSE_RAW_TEXT_JS = """
() => {
    const el = document.querySelector('footer [contenteditable="true"]');
    return el ? (el.innerText || el.textContent || '') : '';
}
"""

_FOCUS_IN_COMPOSE_JS = """
() => {
    const a = document.activeElement;
    return !!(a && a.closest && a.closest('footer [contenteditable="true"]'));
}
"""

# Attachments go in the way a user's Cmd+V does: a paste event carrying the
# files, on the compose box. WA answers with its own preview (caption box +
# send button), so no attach-menu icon has to be found (verified live
# 2026-10-19). A throwaway <input type=file> is filled by path — no file
# bytes through evaluate() — and the page moves them into the paste.
_ATTACH_INPUT_ID = "__wavi_attach"

_ADD_ATTACH_INPUT_JS = """
(id) => {
    const i = document.createElement('input');
    i.type = 'file'; i.multiple = true; i.id = id; i.style.display = 'none';
    document.body.appendChild(i);
}
"""

_PASTE_FILES_JS = """
(id) => {
    const input = document.getElementById(id);
    if (!input) return 0;
    const dt = new DataTransfer();
    for (const f of input.files) dt.items.add(f);
    input.remove();
    const box = document.querySelector('footer [contenteditable="true"]');
    if (!box) return 0;
    box.focus();
    box.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
    return dt.files.length;
}
"""

# The preview's caption box: the one editor outside the chat footer and the
# sidebar (WA labels it "Escribe un mensaje" / "Type a message").
_CAPTION_EDITOR = """
    const cap = [...document.querySelectorAll('[contenteditable="true"]')]
        .find(e => !e.closest('footer') && !e.closest('#side'));
"""

_CAPTION_BOX_JS = """
() => {""" + _CAPTION_EDITOR + """
    if (!cap) return null;
    const r = cap.getBoundingClientRect();
    return {x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)};
}
"""

_FOCUS_IN_CAPTION_JS = """
() => {""" + _CAPTION_EDITOR + """
    return !!(cap && cap.contains(document.activeElement));
}
"""

_CAPTION_TEXT_JS = """
() => {""" + _CAPTION_EDITOR + """
    const ps = cap ? cap.querySelectorAll('p') : [];
    if (!ps.length) return null;  // unknown editor DOM — can't verify
    return [...ps].map(p => p.innerText.replace(/\\n$/, '')).join('\\n');
}
"""

# Escape on the preview asks "¿Quieres descartar la selección?" — confirm it.
_CONFIRM_DISCARD_JS = """
() => {
    const b = [...document.querySelectorAll('[role="dialog"] button')]
        .find(b => /descartar|discard/i.test(b.innerText || ''));
    if (b) b.click();
    return !!b;
}
"""

# An outgoing message still on its way shows the clock tick.
_PENDING_SEND_JS = """
() => !!document.querySelector('#main span[data-icon="msg-time"]')
"""

# Rows of WA's @-mention popup (group chats). Temporary DOM bridge (vision-first
# policy, docs/plan-mejoras.md §4.8) — vision replacement: OCR the rows that
# appear above the compose box after "@" (same idea as vision.find_menu_item)
# → bbox → click. Deliberately not tied to WA class names or roles: every
# visible, row-sized text container directly above the compose box is listed,
# and the caller diffs it against the same listing taken before typing "@",
# so whatever the popup is made of, its rows are the ones that appeared.
# Rows clipped by the popup's own scroll are dropped (elementFromPoint), so a
# returned (x, y) is always clickable.
_MENTION_ROWS_JS = """
() => {
    const ed = document.querySelector('footer [contenteditable="true"]');
    if (!ed) return [];
    const er = ed.getBoundingClientRect();
    const side = document.querySelector('#side');
    const msgs = document.querySelector('#main [role="application"]');
    const q = [];
    const walk = (el) => {
        if (el === side || el === ed || el === msgs) return;
        const r = el.getBoundingClientRect();
        if (r.width >= 120 && r.height >= 24 && r.height <= 90
            && r.bottom <= er.top + 2 && r.bottom >= er.top - 520) {
            const t = (el.innerText || '').trim();
            if (t && t.length <= 80 && t.indexOf('\\n') === t.lastIndexOf('\\n')) q.push([el, r, t]);
        }
        for (const c of el.children) walk(c);
    };
    walk(document.body);
    const rows = [];
    for (const [el, r, t] of q) {
        if (q.some(([o]) => o !== el && el.contains(o))) continue;   // keep the innermost container
        const x = Math.round(r.x + r.width / 2), y = Math.round(r.y + r.height / 2);
        const hit = document.elementFromPoint(x, y);
        if (!hit || !(hit === el || el.contains(hit))) continue;      // clipped / covered
        const name = t.split('\\n')[0].replace(/^~\\s*/, '').trim();
        if (name && !rows.some(o => o.text === t && o.y === y)) rows.push({ name, text: t, x, y });
    }
    return rows;
}
"""


def _same_letters(a: str, b: str) -> bool:
    """Compare ignoring everything but letters/digits — WA's editor rewrites
    list markers ("- " → "• ") and may style markdown, but a lost or extra
    character is a real difference."""
    def keep(s: str) -> str:
        return "".join(ch for ch in s if ch.isalnum())
    return keep(a) == keep(b)


# ── @-mentions (wavi send / reply / edit in groups) ───────────────────────────
# "@" at a word start followed by a name. An email ("jose@gmail.com") has no
# whitespace before its "@" and is left alone.
_MENTION_RE = re.compile(r"(?<!\S)@(?=[^\s@])")
_MENTION_WORD_RE = re.compile(r"[^\s@]+")
_MENTION_MAX_WORDS = 4
_MENTION_TRAIL_PUNCT = ",.;:!?)]}\"'"


def _norm_name(s: str) -> str:
    """Accent-, case- and spacing-insensitive form of a participant name
    ("Matías  Cagnina" == "matias cagnina")."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.replace("~", " ").casefold().split())


def _pick_mention(rows: list[dict], rest: str) -> tuple[dict, int] | None:
    """Which popup row does the text right after "@" name, and how much of
    REST that name covers.

    Names compare as words (letters/digits only), so a contact saved with a
    title or a symbol ("Ing. Javier Villalba ⁕") still matches "@Javier
    Villalba" (RuGIAR 2026-10-30: it tagged the other Javier instead).
    Tries the longest run of words first (up to _MENTION_MAX_WORDS; trailing
    punctuation on the last word is not part of the name): a row whose
    whole name is those words wins, else one row whose name holds them as
    consecutive words, the last one possibly cut short ("@Vito" → "Vito
    Bagni"). Two rows for the same words ("@Matias" with Matias Becerro and
    Matias Cagnina both present) is ambiguous → None → stays plain text.
    Returns (row, end) with END the offset in REST just past the name.
    """
    def name_words(s: str) -> list[str]:
        return re.findall(r"\w+", _norm_name(s))

    def holds(name: list[str], cand: list[str]) -> bool:
        k = len(cand)
        return any(name[i:i + k - 1] == cand[:-1] and name[i + k - 1].startswith(cand[-1])
                   for i in range(len(name) - k + 1))

    words = list(_MENTION_WORD_RE.finditer(rest))[:_MENTION_MAX_WORDS]
    names = [(r, name_words(r.get("name") or "")) for r in rows if r.get("name")]
    names = [(r, n) for r, n in names if n]
    if not words or not names:
        return None
    cands: list[tuple[list[str], int]] = []
    for k in range(len(words), 0, -1):
        last = words[k - 1]
        core = last.group().rstrip(_MENTION_TRAIL_PUNCT)
        if not core:
            continue
        cand = name_words(" ".join([w.group() for w in words[:k - 1]] + [core]))
        # Every typed word must be a whole word of the name: "@Juan-Pablo"
        # splits in two, a word with no letters at all can't name anyone.
        if cand and len(cand) >= k:
            cands.append((cand, last.start() + len(core)))
    for cand, end in cands:                       # whole name, longest first
        hits = [r for r, n in names if n == cand]
        if len(hits) == 1:
            return hits[0], end
    for cand, end in cands:                       # words inside one name, longest first
        hits = [r for r, n in names if holds(n, cand)]
        if len(hits) == 1:
            return hits[0], end
    return None


# ── Edit / reply (wavi edit, wavi reply) ─────────────────────────────────────
# Temporary DOM bridge (vision-first policy, docs/plan-mejoras.md §4.8): the
# rows below are what _locate_message() picks from. Vision replacement: OCR
# the chat bubbles (wavi/vision.py) → bbox → hover the bubble.
# Own messages carry a hidden "Tú:"/"You:" label; data-pre-plain-text holds
# "[5:35 p. m., 8/10/2026] Name: ". Text is rebuilt with emoji <img alt>.
_CHAT_MESSAGES_JS = """
() => {
    const textOf = (el) => {
        let out = '';
        el.childNodes.forEach(n => {
            if (n.nodeType === 3) out += n.textContent;
            else if (n.tagName === 'IMG') out += n.getAttribute('alt') || '';
            else if (n.tagName === 'BR') out += '\\n';
            else out += textOf(n);
        });
        return out;
    };
    // "Tú:" only labels some own bubbles (first of a run); the delivery
    // ticks ("Leído", "Entregado", …) are on every own message and no other.
    const OWN = /^(t[uú]:|you:|le[ií]do|entregado|enviado|pendiente|read|delivered|sent|pending)$/i;
    const rows = [...document.querySelectorAll('#main [data-id]')];
    return rows.map(r => {
            const pre = r.querySelector('[data-pre-plain-text]');
            const quote = r.querySelector('[data-testid="quoted-message"]');
            // A multi-line message is split into one selectable-text per
            // paragraph (DataLake 2026-11-27: only the last one was read, so
            // edit's verification saw "Sueldo.net" instead of the whole text).
            const all = [...r.querySelectorAll('[data-testid="selectable-text"]')]
                .filter(e => !(quote && quote.contains(e)));
            const bodies = all.filter(e => !all.some(o => o !== e && o.contains(e)));
            return {
                id: r.getAttribute('data-id'),
                own: [...r.querySelectorAll('[aria-label]')].some(e =>
                    OWN.test((e.getAttribute('aria-label') || '').trim())),
                pre: pre ? pre.getAttribute('data-pre-plain-text') : null,
                text: bodies.map(textOf).join('\\n'),
                quoted: quote ? (quote.innerText || '') : null,
            };
        }).filter(m => m.pre || m.text);
}
"""

# Text of the quote panel WA shows above the compose box after "Responder":
# everything in the footer except the editor itself. null → no footer.
_REPLY_PREVIEW_JS = """
() => {
    const f = document.querySelector('#main footer');
    if (!f) return null;
    const c = f.cloneNode(true);
    c.querySelectorAll('[contenteditable="true"]').forEach(e => e.remove());
    return (c.innerText || '').trim();
}
"""


def _pre_sender(pre: str | None) -> str:
    """'[4:38 p. m., 8/10/2026] Matias Becerro: ' → 'Matias Becerro'."""
    if not pre or "] " not in pre:
        return ""
    return pre.split("] ", 1)[1].rstrip().rstrip(":").strip()


class MessageNotFound(RuntimeError):
    """No message matched — the caller may scroll and look again."""


def _row_sender(m: dict) -> str:
    return m.get("sender") or _pre_sender(m.get("pre"))


def _row_when(m: dict) -> str:
    return m.get("timestamp") or m.get("pre") or "?"


def _locate_message(
    rows: list[dict], match: str, *, sender: str | None = None,
    index: int | None = None, own_only: bool = False,
) -> dict:
    """Pick exactly one chat message whose text contains MATCH (accent/case
    insensitive). SENDER narrows by the sender's name; INDEX (1-based,
    oldest first) picks among several hits. Zero hits raise MessageNotFound;
    several without INDEX raise RuntimeError listing what was seen."""
    pool = [m for m in rows if m.get("own")] if own_only else rows
    kind = "mensaje propio" if own_only else "mensaje"
    q = _normalize_name(match)
    hits = [m for m in pool if q and q in _normalize_name(m.get("text") or "")]
    if sender:
        sq = _normalize_name(sender)
        hits = [m for m in hits if sq in _normalize_name(_row_sender(m))]
    if not hits:
        of = f" de '{sender}'" if sender else ""
        raise MessageNotFound(
            f"No encontré un {kind}{of} que contenga '{match}' entre los "
            f"{len(pool)} mensajes {'propios ' if own_only else ''}a la vista."
        )
    if index is not None:
        if not 1 <= index <= len(hits):
            raise RuntimeError(f"--index {index} fuera de rango: hay {len(hits)} coincidencia(s).")
        return hits[index - 1]
    if len(hits) > 1:
        lines = "\n".join(
            f"  {i}. {_row_when(m)} {_row_sender(m) or '?'}: {m['text'][:60]!r}"
            for i, m in enumerate(hits, 1))
        raise RuntimeError(
            f"Hay {len(hits)} {kind.replace('mensaje', 'mensajes').replace('propio', 'propios')} "
            f"que contienen '{match}' — usá un fragmento más específico"
            f"{'' if own_only else ' o --index N'}:\n{lines}"
        )
    return hits[0]


def _strip_vs(s: str) -> str:
    """Drop emoji variation selectors and skin tones: WA labels ❤️ while a
    user may type ❤, and the quick bar holds the account's own tone — 👍🏻,
    not 👍 (DataLake 2026-11-25: 👍 'not found', wavi went for the '+')."""
    return re.sub("[\ufe0f\U0001F3FB-\U0001F3FF]", "", s or "").strip()


def _same_emoji(a: str, b: str) -> bool:
    return _strip_vs(a) == _strip_vs(b)


def _dom_message_text(text: str | None) -> str:
    """A message row's innerText without the trailing time / reaction
    lines ("10:43 a. m.", "🔥")."""
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    keep = [ln for ln in lines
            if not re.fullmatch(r"\d{1,2}:\d{2}(\s*[ap]\.?\s*m\.?)?", ln, re.I)
            and any(ch.isalnum() for ch in ln)]
    return " ".join(keep)[:200]


def _is_reaction_word(s: str) -> bool:
    """Whether a reaction argument is a word to search ("fuego") rather than
    an emoji (anything with a letter in it)."""
    return any(ch.isalpha() for ch in s)


def _roughly_contains(hay: str | None, needle: str | None, min_ratio: float = 0.8) -> bool:
    """NEEDLE appears in HAY allowing for OCR slips (letters only, accents
    and case ignored): exact containment, or a same-length window of HAY
    that is at least MIN_RATIO similar."""
    from difflib import SequenceMatcher

    def keep(s: str) -> str:
        return "".join(ch for ch in _normalize_name(s or "") if ch.isalnum())
    h, n = keep(hay), keep(needle)[:40]
    if not n:
        return False
    if n in h:
        return True
    step = max(1, len(n) // 8)
    return any(SequenceMatcher(None, h[i:i + len(n)], n).ratio() >= min_ratio
               for i in range(0, max(1, len(h) - len(n) + 1), step))


_OPEN_MSG_MENU_JS = """
(id) => {
    const row = document.querySelector('#main [data-id="' + id + '"]');
    if (!row) return false;
    const btn = [...row.querySelectorAll('[aria-label]')].find(e =>
        /opciones del mensaje|message options|context menu|men[uú] contextual/i.test(e.getAttribute('aria-label')));
    if (!btn) return false;
    btn.click();
    return true;
}
"""

_MSG_BUBBLE_POS_JS = """
(id) => {
    const row = document.querySelector('#main [data-id="' + id + '"]');
    if (!row) return null;
    const el = row.querySelector('[data-testid="msg-container"]') || row;
    el.scrollIntoView({block: 'center'});
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)};
}
"""

_CLICK_MENU_ITEM_JS = """
(labels) => {
    const want = labels.map(l => l.toLowerCase());
    const it = [...document.querySelectorAll('[role="menuitem"]')].find(e =>
        want.includes((e.innerText || '').trim().toLowerCase()));
    if (!it) return false;
    it.click();
    return true;
}
"""
_EDIT_DIALOG_TEXT_JS = """
() => {
    const d = document.querySelector('[role="dialog"]');
    const ed = d && d.querySelector('[contenteditable="true"]');
    if (!ed) return null;
    const ps = ed.querySelectorAll('p');
    const line = (p) => {
        let out = '';
        p.childNodes.forEach(function walk(n) {
            if (n.nodeType === 3) out += n.textContent;
            else if (n.tagName === 'IMG') out += n.getAttribute('alt') || '';
            else n.childNodes.forEach(walk);
        });
        return out;
    };
    return ps.length ? [...ps].map(line).join('\\n') : ed.innerText;
}
"""

_EDIT_DIALOG_FOCUS_JS = """
() => {
    const a = document.activeElement;
    return !!(a && a.closest && a.closest('[role="dialog"] [contenteditable="true"]'));
}
"""

_CLICK_SEND_EDIT_JS = """
() => {
    const d = document.querySelector('[role="dialog"]');
    if (!d) return false;
    const b = [...d.querySelectorAll('[aria-label]')].find(e =>
        /editado|edited/i.test(e.getAttribute('aria-label')));
    if (!b) return false;
    (b.closest('button') || b).click();
    return true;
}
"""

# ── Reactions ─────────────────────────────────────────────────────────────
# Mapped live 2026-11-25 (WA Web, es-AR). Right-clicking a message opens its
# menu with a quick-reaction bar on top: six <button>s each holding an
# <img alt="👍">, the one already chosen by me with aria-pressed="true"
# (clicking it again REMOVES the reaction), and a "+" button
# aria-label="Reaccionar al mensaje" that opens the full picker — an
# <input aria-label="Busca una reacción"> (searches by word: "fuego", not
# by pasting 🔥) over a scrolling grid of span[data-emoji]. A reacted
# message shows a [data-testid="reaction-bubble"] labelled "Reacción 👍. …".
# Temporary DOM bridge (vision-first policy): emoji can't be OCR'd.
_REACTION_BAR_JS = """() => {
    const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const pt = e => { const r = e.getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; };
    const quick = [...document.querySelectorAll('[role=menu] button img[alt], [role=dialog] button img[alt]')]
        .filter(vis).map(i => ({emoji: i.alt, pressed: i.closest('button').getAttribute('aria-pressed') === 'true',
                                ...pt(i.closest('button'))}));
    let more = [...document.querySelectorAll('button[aria-label="Reaccionar al mensaje"], button[aria-label="React to message"]')].find(vis);
    if (!more && quick.length) {
        // The "+" is not always labelled that way (live 2026-11-25, a group
        // message I had already reacted to): it is the bar's one button
        // without an emoji in it.
        let bar = document.elementFromPoint(quick[0].x, quick[0].y);
        bar = bar && bar.closest('button');
        while (bar && bar.querySelectorAll('button img[alt]').length < quick.length) bar = bar.parentElement;
        more = bar && [...bar.querySelectorAll('button')].find(b => vis(b) && !b.querySelector('img[alt]'));
    }
    if (!quick.length && !more) return null;
    return {quick, more: more ? pt(more) : null};
}"""

# The message row under a point: {id, text} (text = its visible innerText).
_MSG_AT_POINT_JS = """([x, y]) => {
    const el = document.elementFromPoint(x, y);
    const row = el && el.closest('#main [data-id]');
    if (!row) return null;
    return {id: row.getAttribute('data-id'), text: (row.innerText || '').slice(0, 2000)};
}"""

# Reactions shown under message ID: the reaction-bubble's label, or null.
_MSG_REACTIONS_JS = """(id) => {
    const row = document.querySelector('#main [data-id="' + id + '"]');
    const b = row && row.querySelector('[data-testid="reaction-bubble"]');
    return b ? (b.getAttribute('aria-label') || b.innerText || '') : null;
}"""

# Where to right-click message ID now: on its text (or its bubble), since
# adding a reaction grows the bubble and scrolls the chat (live
# 2026-11-25: the verify click at the old spot opened nothing).
_MSG_TEXT_POINT_JS = """(id) => {
    const row = document.querySelector('#main [data-id="' + id + '"]');
    if (!row) return null;
    const el = row.querySelector('.selectable-text') || row.querySelector('[data-testid="msg-container"]') || row;
    const r = el.getBoundingClientRect();
    if (!r.width) return null;
    return {x: Math.round(r.x + Math.min(30, r.width / 2)), y: Math.round(r.y + Math.min(10, r.height / 2))};
}"""

_PICKER_SEARCH_JS = """() => {
    const i = document.querySelector('input[aria-label="Busca una reacción"], input[aria-label="Search reaction"]');
    if (!i) return null;
    const r = i.getBoundingClientRect();
    return {x: r.x + r.width / 2, y: r.y + r.height / 2};
}"""

# Find EMOJI (or, with FIRST, the first result) in the open picker grid; if
# it isn't rendered, scroll the grid one step: {x, y} | {scrolled, end}.
_PICKER_FIND_JS = """([emoji, first]) => {
    const norm = s => (s || '').replace(/\\uFE0F|\\uD83C[\\uDFFB-\\uDFFF]/g, '');
    const cells = [...document.querySelectorAll('span[data-emoji]')].filter(e => {
        const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
    const hit = first ? cells[0] : cells.find(e => norm(e.getAttribute('data-emoji')) === norm(emoji));
    if (hit) {
        // Rendered is not visible: the grid clips rows above/below its view
        // (live 2026-11-25: 🎉 found at y=1772, under the picker — the
        // click landed elsewhere). Bring it into view and make sure the
        // point really hits it.
        hit.scrollIntoView({block: 'center'});
        const r = hit.getBoundingClientRect();
        const x = r.x + r.width / 2, y = r.y + r.height / 2;
        const at = document.elementFromPoint(x, y);
        if (!(at && (at === hit || hit.contains(at) || at.contains(hit)))) return null;
        return {x, y, emoji: hit.getAttribute('data-emoji')};
    }
    if (first || !cells.length) return null;
    let box = cells[0].parentElement;
    while (box && box.scrollHeight <= box.clientHeight + 4) box = box.parentElement;
    if (!box) return null;
    const before = box.scrollTop;
    box.scrollTop = before + box.clientHeight * 0.8;
    return {scrolled: true, end: box.scrollTop === before};
}"""


EDIT_WINDOW_MIN = 15

_PRE_RE = __import__("re").compile(r"^\[(?P<time>[^,\]]+),\s*(?P<date>[^\]]+)\]")


def _parse_pre_plain(pre: str | None, day_first: bool | None = None):
    """'[5:35 p. m., 8/10/2026] Name: ' → datetime (session's date order)."""
    from datetime import datetime as _DT

    from wavi.vision import _parse_time_str, split_numeric_date
    m = _PRE_RE.match(pre or "")
    if not m:
        return None
    hhmm = _parse_time_str(m.group("time"))
    parts = m.group("date").strip().split("/")
    if not hhmm or len(parts) != 3:
        return None
    try:
        a, b, y = (int(x) for x in parts)
        d, mo = split_numeric_date(a, b, day_first)
        h, mi = (int(x) for x in hhmm.split(":"))
        return _DT(y if y > 100 else 2000 + y, mo, d, h, mi)
    except ValueError:
        return None


# WA's own UI language (<html lang>; navigator.language is Chrome's and can
# differ) plus the dates of the loaded messages — see vision.infer_day_first.
_DATE_ORDER_SIGNALS_JS = """
() => ({
    lang: document.documentElement.lang || null,
    dates: [...document.querySelectorAll('#main [data-pre-plain-text]')]
        .map(e => e.getAttribute('data-pre-plain-text')),
})
"""


_CHECK_COMPOSE_EMPTY_JS = """
() => {
    const sels = [
        'footer [contenteditable="true"]',
        '#main footer [contenteditable="true"]',
        '[data-tab][contenteditable="true"]',
        '[data-testid="conversation-compose-box-input"]',
    ];
    for (const s of sels) {
        const el = document.querySelector(s);
        if (el) return (el.innerText || el.textContent || '').trim() === '';
    }
    return true;
}
"""

# DOM signal: span[data-icon="send"] — the send arrow button in the compose footer.
# Vision fallback: locate the send-arrow icon near the bottom-right of #main via screenshot.
_CLICK_SEND_BTN_JS = """
() => {
    // Prefer the icon-based selector (locale-agnostic).
    // Fall back to aria-label in Spanish and English.
    const iconEl = document.querySelector('span[data-icon="send"]');
    if (iconEl) {
        const btn = iconEl.closest('button') || iconEl;
        btn.click();
        return true;
    }
    for (const lbl of ['Enviar', 'Send']) {
        const btn = document.querySelector(`button[aria-label="${lbl}"]`);
        if (btn) { btn.click(); return true; }
    }
    return false;
}
"""

# NOT the primary path anymore — see navigate_to_new_chat() below, which
# tries vision first (locate_new_chat_button() in wavi/vision_grounding.py)
# and only falls back to this DOM lookup if vision can't find anything
# (missing extra/weights, or a screen this function isn't calibrated for).
# Kept only as a temporary, strategic bridge for that fallback case — per
# project policy (docs/plan-mejoras.md §4.8), a DOM patch is never treated
# as the permanent resolution for a signal vision can locate instead, even
# when the patch itself is correct. This is that patch:
#
# DOM signal: span[data-icon="new-chat-outline"] (left sidebar compose button).
# Confirmed broken against a live session, 2026-09-18: WA replaced the
# pencil icon with a green "+" button that carries no data-icon attribute
# at all anymore — inspected live via 'wavi debug-open', the only remaining
# anchor is aria-label="Nuevo chat" (its SVG <title> is "ic-add", shared
# with an unrelated "Nueva lista" button elsewhere in the DOM, so the icon
# alone is ambiguous; aria-label is the one attribute that picks out this
# specific button). Kept the old data-icon lookups first in case a future
# WA build reverts, same locale-agnostic-first, aria-label-fallback pattern
# as _CLICK_SEND_BTN_JS above.
_OPEN_NEW_CHAT_JS = """
() => {
    const icon = document.querySelector('span[data-icon="new-chat-outline"]') ||
                 document.querySelector('span[data-icon="new-chat-alt"]');
    if (icon) {
        const btn = icon.closest('button');
        if (btn) { btn.click(); return true; }
    }
    for (const lbl of ['Nuevo chat', 'New chat']) {
        const btn = document.querySelector(`button[aria-label="${lbl}"]`);
        if (btn) { btn.click(); return true; }
    }
    return false;
}
"""

# DOM signal: [role="listitem"] > [role="gridcell"] inside the "Nuevo chat" panel.
# Vision fallback: OCR the panel — contact names appear as a vertical list of
#   strings in a fixed-width column on the left side of the screen.
_EXTRACT_CONTACTS_JS = """
() => {
    const items = document.querySelectorAll('[role="listitem"]');
    const contacts = [];
    items.forEach(item => {
        const btn = item.querySelector('[role="button"]');
        if (!btn) return;
        const gridcell = item.querySelector('[role="gridcell"]');
        if (!gridcell) return;
        const name = gridcell.textContent.trim();
        if (!name) return;
        const contentDiv = gridcell.parentElement;
        const subtitleEl = contentDiv
            ? [...contentDiv.children].find(c => c !== gridcell)
            : null;
        const subtitle = subtitleEl ? subtitleEl.textContent.trim() : '';
        contacts.push({ name, subtitle });
    });
    return contacts;
}
"""

# DOM signal: span[data-icon="back-refreshed"] — the back arrow in the "Nuevo chat" header.
# Vision fallback: locate a left-pointing arrow icon in the top-left of the left panel.
_CLOSE_NEW_CHAT_JS = """
() => {
    const icon = document.querySelector('span[data-icon="back-refreshed"]');
    if (!icon) return false;
    const btn = icon.closest('button');
    if (!btn) return false;
    btn.click();
    return true;
}
"""

# DOM signal: span[data-icon="search-back-btn"] or [data-testid="back"] inside #side/#pane-side.
# Clicking the search back button exits search mode and restores the normal sidebar — the only
# clean exit when the sidebar search bar is filled but the page focus is elsewhere (e.g. after
# navigate_to_contact opens a chat and leaves the search bar filled but unfocused).
# Fallback: clear the input value directly via React's native setter so the framework detects
# the change without needing DOM focus.
# Vision fallback: locate the left-pointing arrow at the left edge of the sidebar search bar.
_CLEAR_SIDEBAR_SEARCH_JS = """
() => {
    // Try to click the search back button (exits search mode entirely).
    const backBtn =
        document.querySelector('span[data-icon="search-back-btn"]')?.closest('button')
     || document.querySelector('#side [data-testid="back"]')
     || document.querySelector('#pane-side [data-testid="back"]');
    if (backBtn) {
        backBtn.click();
        return 'back_btn';
    }
    // Fallback: find the sidebar search input and clear it programmatically.
    // React controls the input value, so we use the native setter to bypass
    // the synthetic event layer and then fire 'input' so React reconciles.
    const inp =
        document.querySelector('[data-testid="search-input"]')
     || document.querySelector('#side input[type="text"]')
     || document.querySelector('#pane-side input[type="text"]');
    if (inp && inp.value) {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(inp, '');
        inp.dispatchEvent(new Event('input', { bubbles: true }));
        return 'cleared_input';
    }
    return null;
}
"""

_CONTACTS_SCROLL_STATE_JS = """
() => {
    const firstItem = document.querySelector('[role="listitem"]');
    if (!firstItem) return null;
    let el = firstItem.parentElement;
    while (el && el !== document.body) {
        const style = window.getComputedStyle(el);
        const ov = style.overflow + ' ' + style.overflowY;
        if ((ov.includes('auto') || ov.includes('scroll')) && el.scrollHeight > el.clientHeight) {
            return { scrollTop: el.scrollTop, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
        }
        el = el.parentElement;
    }
    return null;
}
"""

_SCROLL_CONTACTS_DOWN_JS = """
(pixels) => {
    const firstItem = document.querySelector('[role="listitem"]');
    if (!firstItem) return null;
    let el = firstItem.parentElement;
    while (el && el !== document.body) {
        const style = window.getComputedStyle(el);
        const ov = style.overflow + ' ' + style.overflowY;
        if ((ov.includes('auto') || ov.includes('scroll')) && el.scrollHeight > el.clientHeight) {
            const before = el.scrollTop;
            el.scrollTop += pixels;
            return { before, after: el.scrollTop };
        }
        el = el.parentElement;
    }
    return null;
}
"""

_EXTRACT_VISIBLE_CONTACTS_JS = """
() => {
    const items = document.querySelectorAll('[role="listitem"]');
    const contacts = [];
    const vh = window.innerHeight;
    items.forEach(item => {
        const btn = item.querySelector('[role="button"]');
        if (!btn) return;
        const gridcell = item.querySelector('[role="gridcell"]');
        if (!gridcell) return;
        const name = gridcell.textContent.trim();
        if (!name) return;
        const rect = item.getBoundingClientRect();
        if (rect.bottom < 0 || rect.top > vh) return;
        const contentDiv = gridcell.parentElement;
        const subtitleEl = contentDiv
            ? [...contentDiv.children].find(c => c !== gridcell)
            : null;
        const subtitle = subtitleEl ? subtitleEl.textContent.trim() : '';
        contacts.push({ name, subtitle, vy: rect.top + rect.height / 2 });
    });
    return contacts;
}
"""

# DOM signals used by this function:
#   - Root:      [data-testid="chat-list"] or #pane-side
#   - Cells:     [data-testid="cell-frame-container"] or li[role="listitem"]
#   - Name:      [data-testid="cell-frame-title"] > span[title]  ← title attr = clean name
#   - Preview:   various subtitle selectors (see inline comments)
#   - Timestamp: [data-testid="cell-frame-timestamp"]
#   - Direction: span[data-icon="msg-check|msg-dbl-check|msg-dbl-check-ack|msg-time"]
#                present → outbound; absent → inbound
#
# Vision fallback: screenshot the sidebar, OCR each visible row.
#   - Name: first bold/large text per row (left-aligned)
#   - Preview: smaller text below the name
#   - Timestamp: right-aligned text in the row header
#   - Direction: presence of a tick icon (✓ or ✓✓) to the left of the preview text
_EXTRACT_SIDEBAR_UPDATES_JS = """
() => {
    const chatList = document.querySelector('[data-testid="chat-list"]')
                  || document.querySelector('#pane-side');
    if (!chatList) return [];

    const results = [];
    const cells = chatList.querySelectorAll(
        '[data-testid="cell-frame-container"], li[role="listitem"], [role="listitem"]'
    );

    cells.forEach(cell => {
        // Contact name: prefer span with title attribute (clean, no badge text)
        const titleEl = cell.querySelector('[data-testid="cell-frame-title"] span[title]')
                     || cell.querySelector('span[title]')
                     || cell.querySelector('[data-testid="cell-frame-title"]');
        const name = titleEl
            ? (titleEl.getAttribute('title') || titleEl.textContent || '').trim()
            : '';
        if (!name) return;

        // Last message preview
        const subtitleEl = cell.querySelector('[data-testid="last-msg-status"] ~ span')
                        || cell.querySelector('[data-testid="cell-frame-secondary-detail"] span[dir]')
                        || cell.querySelector('span[data-testid="last-msg"]')
                        || cell.querySelector('span[dir="ltr"] ~ span[dir="auto"]')
                        || cell.querySelector('span[dir="ltr"]');
        const last_message = subtitleEl
            ? (subtitleEl.textContent || '').trim()
            : '';

        // Timestamp
        const tsEl = cell.querySelector('[data-testid="cell-frame-timestamp"]')
                  || cell.querySelector('div[class*="last-msg-time"] span')
                  || cell.querySelector('span[dir="auto"] ~ div span');
        const timestamp = tsEl ? (tsEl.textContent || '').trim() : '';

        // Direction: outbound messages have a delivery-status tick icon;
        // inbound messages never show those icons in the sidebar.
        const tickIcon = cell.querySelector(
            'span[data-icon="msg-check"], span[data-icon="msg-dbl-check"], ' +
            'span[data-icon="msg-dbl-check-ack"], span[data-icon="msg-time"]'
        );
        const direction = tickIcon ? 'outbound' : 'inbound';

        results.push({ name, last_message, timestamp, direction });
    });

    return results;
}
"""

# Search-box results: WA groups matches under "Chats" / "Contactos" /
# "Grupos en común" / "Mensajes" headers, and the SAME display name can
# legitimately appear more than once (an existing chat plus one or more
# unrelated contacts sharing that name) — see ADR-010 / navigate_to_contact.
# We deliberately do NOT try to tell sections apart here (fragile: headers
# aren't tagged with a stable selector); instead every distinct
# (name, subtitle) row is surfaced so the caller can disambiguate with a
# human instead of guessing.
# The self-chat ("Name (Tú)") is not a cell-frame-container: WA renders it
# as [data-testid="message-yourself-row"], with its time in
# cell-frame-primary-detail — without both it never shows up as a result
# (seen 2026-10-08). DOM bridge until search moves to vision.
_RESULT_ROW_SEL = '[data-testid="cell-frame-container"], [data-testid="message-yourself-row"]'

_SEARCH_RESULTS_JS = """
() => {
    const cells = document.querySelectorAll('""" + _RESULT_ROW_SEL + """');
    const out = [];
    const side = document.querySelector('#pane-side') || document.querySelector('#side') || document;
    const headers = [];
    side.querySelectorAll('div, span, h2, h3').forEach((el) => {
        if (el.children.length > 1) return;
        const t = (el.innerText || '').trim();
        if (!/^(chats|contactos|contacts|mensajes|messages|grupos en común|groups in common)$/i.test(t)) return;
        if (el.closest('""" + _RESULT_ROW_SEL + """')) return;
        headers.push({ text: t.toLowerCase(), y: el.getBoundingClientRect().y });
    });
    cells.forEach((cell) => {
        const titleEl = cell.querySelector('[data-testid="cell-frame-title"] span[title]')
                     || cell.querySelector('span[title]')
                     || cell.querySelector('[data-testid="cell-frame-title"]');
        const name = titleEl
            ? (titleEl.getAttribute('title') || titleEl.textContent || '').trim()
            : '';
        if (!name) return;

        const subtitleEl = cell.querySelector('[data-testid="cell-frame-secondary-detail"] span')
                        || cell.querySelector('[data-testid="cell-frame-secondary-detail"]');
        const subtitle = subtitleEl ? (subtitleEl.textContent || '').trim() : '';

        // Only present on actual chats (Chats section) — a bare saved/unsaved
        // contact with no conversation history has no last-activity time.
        // Used to rank real chats above never-messaged contacts when a name
        // is ambiguous, without trying to parse WA's date/time formats.
        const tsEl = cell.querySelector('[data-testid="cell-frame-timestamp"]')
                  || cell.querySelector('[data-testid="cell-frame-primary-detail"]');
        const last_activity = tsEl ? (tsEl.textContent || '').trim() : '';

        const rect = cell.getBoundingClientRect();
        // Section header above the row ("Chats", "Contactos", "Mensajes"...):
        // a phone-number search must not pick a chat whose MESSAGE merely
        // contains the number.
        let section = '';
        let best = -Infinity;
        headers.forEach((h) => {
            if (h.y <= rect.y && h.y > best) { best = h.y; section = h.text; }
        });
        out.push({
            name,
            subtitle,
            section,
            last_activity,
            x: Math.round(rect.x + rect.width / 2),
            y: Math.round(rect.y + rect.height / 2),
        });
    });
    return out;
}
"""


# ── Helpers ───────────────────────────────────────────────────────────────────

def _normalize_name(s: str) -> str:
    """Lowercase, strip accents, collapse whitespace — for name matching."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return " ".join(s.lower().split())


# Initials avatar text: 1-3 uppercase letters, no spaces ("LC", "JT", "M").
_INITIALS_RE = re.compile(r"^[^\W\d_]{1,3}$")


# ── Group members (wavi members) ─────────────────────────────────────────────
# DOM signals (2026-12-04, WA Web es-AR):
#   - The group info drawer is the visible <section> whose text has
#     "N miembros"; member rows are its [role=listitem] after that header.
#   - Saved contacts show only their name (+ status); unsaved ones show
#     "~PushName" and the phone number; an initials avatar ("F") may come
#     first; admins carry "Admin. del grupo". "N más" expands the list inline.
#   - Clicking a row opens "Info. del contacto" (phone in its text); Escape
#     goes back to the group info.
# Vision fallback: OCR the drawer — names are the bold lines, phones match
# _PHONE_LINE_RE, the "N más" button is a plain text row.
_MEMBERS_SECTION = r"""
const sec = [...document.querySelectorAll('section')].find(s => {
    const r = s.getBoundingClientRect();
    return r.width > 50 && r.height > 50 && /\d+ miembros/.test(s.innerText || '');
});
"""

_MEMBERS_STATE_JS = "() => {" + _MEMBERS_SECTION + r"""
    if (!sec) return null;
    const m = (sec.innerText || '').match(/(\d+) miembros/);
    const skip = /^(Añadir miembro|Enlace de invitación al grupo|\d+:\d+)$/;
    const rows = [];
    for (const it of sec.querySelectorAll('[role=listitem]')) {
        const lines = (it.innerText || '').split('\n').map(x => x.trim()).filter(Boolean);
        if (!lines.length || skip.test(lines[0])) continue;
        if (!it.querySelector('[title]')) continue;
        const r = it.getBoundingClientRect();
        rows.push({lines, x: r.left + r.width / 2, y: r.top + r.height / 2,
                   visible: r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight});
    }
    const more = [...sec.querySelectorAll('[role=button]')]
        .some(b => /^\d+ más$/.test((b.innerText || '').trim()));
    let el = sec, scroll = null;
    while (el && el !== document.body) {
        const st = getComputedStyle(el);
        if (/(auto|scroll)/.test(st.overflowY) && el.scrollHeight > el.clientHeight) {
            scroll = {top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight};
            break;
        }
        el = el.parentElement;
    }
    return {count: m ? parseInt(m[1], 10) : null, rows, more, scroll};
}"""

_MEMBERS_EXPAND_JS = "() => {" + _MEMBERS_SECTION + r"""
    if (!sec) return false;
    const b = [...sec.querySelectorAll('[role=button]')]
        .find(b => /^\d+ más$/.test((b.innerText || '').trim()));
    if (!b) return false;
    b.click();
    return true;
}"""

_MEMBERS_SCROLL_JS = "(px) => {" + _MEMBERS_SECTION + r"""
    if (!sec) return null;
    let el = sec;
    while (el && el !== document.body) {
        const st = getComputedStyle(el);
        if (/(auto|scroll)/.test(st.overflowY) && el.scrollHeight > el.clientHeight) {
            const before = el.scrollTop;
            if (px === null) el.scrollTop = 0; else el.scrollTop += px;
            return {before, after: el.scrollTop};
        }
        el = el.parentElement;
    }
    return null;
}"""

_MEMBER_ROW_CENTER_JS = "(key) => {" + _MEMBERS_SECTION + r"""
    if (!sec) return null;
    for (const it of sec.querySelectorAll('[role=listitem]')) {
        const lines = (it.innerText || '').split('\n').map(x => x.trim()).filter(Boolean);
        if (lines.join('\n') !== key) continue;
        it.scrollIntoView({block: 'center'});
        const r = it.getBoundingClientRect();
        return [r.left + r.width / 2, r.top + r.height / 2];
    }
    return null;
}"""

# Lines of the visible right-hand drawers that are not the group info —
# i.e. the "Info. del contacto" opened by clicking a member.
_CONTACT_DRAWER_LINES_JS = r"""() => {
    const out = [];
    for (const s of document.querySelectorAll('section')) {
        const r = s.getBoundingClientRect();
        if (r.width < 50 || r.height < 50) continue;
        const t = s.innerText || '';
        if (/\d+ miembros/.test(t)) continue;
        out.push(...t.split('\n').map(x => x.trim()).filter(Boolean));
    }
    return out;
}"""

_PHONE_LINE_RE = re.compile(r"^\+?\d[\d\s\-().]{5,}\d$")
_ADMIN_RE = re.compile(r"^(admin\.? del grupo|group admin|admin)$", re.I)
_SELF_NAMES = {"tú", "tu", "you"}


def _parse_member_row(lines: list[str]) -> dict:
    """One group-info member row (its innerText LINES) as
    {name, phone, saved, admin, self, status}.

    "Tú" is the session's own account; a leading initials avatar ("F") is
    skipped; "~Name" is an unsaved contact's push name (saved=False), whose
    phone WA prints in the row; "Admin. del grupo" marks admins; what's
    left is the status line."""
    lines = [ln.strip() for ln in lines if ln and ln.strip()]
    if len(lines) > 1 and _INITIALS_RE.match(lines[0]) and lines[0].isupper() \
            and lines[1].startswith("~"):
        lines = lines[1:]
    out = {"name": None, "phone": None, "saved": True, "admin": False,
           "self": False, "status": None}
    if not lines:
        return out
    first, rest = lines[0], lines[1:]
    if first.casefold() in _SELF_NAMES:
        out["self"] = True
        out["name"] = first
        rest = [ln for ln in rest if not ln.lower().startswith("añadir etiqueta")]
        if rest:
            out["status"] = rest[0]  # the account's own push name
        return out
    if first.startswith("~"):
        out["saved"] = False
        first = first[1:].strip()
    elif _PHONE_LINE_RE.match(first):
        out["saved"] = False
        out["phone"] = first
        first = ""
    out["name"] = first or None
    status = []
    for ln in rest:
        if _ADMIN_RE.match(ln):
            out["admin"] = True
        elif out["phone"] is None and _PHONE_LINE_RE.match(ln):
            out["phone"] = ln
        else:
            status.append(ln)
    if status:
        out["status"] = " ".join(status)
    return out


def _phone_in_lines(lines: list[str]) -> str | None:
    """First line that is a whole phone number (contact-info drawer)."""
    for ln in lines:
        if _PHONE_LINE_RE.match(ln.strip()):
            return ln.strip()
    return None


def _header_title(lines: list[str]) -> str | None:
    """The chat's display name among the header LINES: the first line, unless
    it is an initials avatar and a real name follows it."""
    if not lines:
        return None
    first = lines[0]
    if len(lines) > 1 and _INITIALS_RE.match(first) and first.isupper():
        return lines[1]
    return first


def _name_matches(query: str, candidate_name: str) -> bool:
    """True if CANDIDATE_NAME could plausibly be what QUERY refers to.

    WA's search also returns rows from unrelated "shared groups" — a group
    whose own name doesn't contain the query at all, just because the
    person being searched for is a member. Those must never be presented as
    if they were a match on the query itself.
    """
    q, c = _normalize_name(query), _normalize_name(candidate_name)
    return q in c or c in q


_PHONE_QUERY_RE = re.compile(r"^\+?[\d\s\-().]+$")
_SHARED_GROUP_RE = re.compile(
    r"tambi[eé]n est[aá]n? en este grupo|(is|are) also in this group", re.IGNORECASE
)
_NOT_A_CHAT_SECTIONS = {"mensajes", "messages", "grupos en común", "groups in common"}


def _phone_digits(query: str) -> str | None:
    """The digits of QUERY when it is a phone number ("+54 9 11 5561-2767"),
    else None."""
    if not _PHONE_QUERY_RE.match(query.strip()):
        return None
    digits = re.sub(r"\D", "", query)
    return digits if len(digits) >= 7 else None


# What /send?phone=<n> ended in: "chat" (conversation open), "invalid" (WA's
# "the phone number shared via url is invalid" popup), "qr" (auth lost) or
# null (still loading).
_SEND_PHONE_OUTCOME_JS = """() => {
    if (document.querySelector('[data-testid="conversation-panel-messages"]')
        || document.querySelector('#main footer [contenteditable="true"]')) return 'chat';
    const dlg = document.querySelector('[role="dialog"], [data-animate-modal-popup="true"]');
    if (dlg && /no es válido|not valid|invalid|inválido/i.test(dlg.innerText || '')) return 'invalid';
    if (document.querySelector('[data-testid="qrcode"], div[data-ref] canvas')) return 'qr';
    return null;
}"""


# ── "Nuevo contacto" form (New chat panel → Nuevo contacto) ────────────────
# Temporary DOM bridge (see the vision-first policy): every lookup returns
# coordinates and wavi clicks/types like a person, never through a locator.
# Mapped live 2026-11-24 (WA Web, es-AR): contenteditable fields with
# aria-label Nombre / Apellido, a country button "AR +54" whose listbox
# filters by the code's digits (typing "598" leaves "Uruguay +598"), an
# <input aria-label="Número de teléfono"> for the national number, a
# role=switch "Sincronizar contacto con el teléfono", and a "Guardar
# contacto" button that only shows up once the number is valid.
_BTN_BY_TEXT_JS = """(label) => {
    const want = label.toLowerCase();
    const el = [...document.querySelectorAll('#app [role=button], #app button, #app div[tabindex]')]
        .find(e => ((e.innerText || e.getAttribute('aria-label') || '').trim().toLowerCase() === want));
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return null;
    return {x: r.x + r.width / 2, y: r.y + r.height / 2};
}"""

_CONTACT_FORM_FIELD_JS = """(label) => {
    const el = [...document.querySelectorAll('#app [aria-label]')]
        .find(e => e.getAttribute('aria-label') === label
                   && (e.isContentEditable || e.tagName === 'INPUT'));
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {x: r.x + r.width / 2, y: r.y + r.height / 2,
            focused: document.activeElement === el || el.contains(document.activeElement),
            text: (el.tagName === 'INPUT' ? el.value : el.innerText || '').trim(),
            checked: el.tagName === 'INPUT' ? !!el.checked : null};
}"""

# Selected country button ("AR +54") → {code, x, y}.
_CONTACT_FORM_COUNTRY_JS = """() => {
    const el = [...document.querySelectorAll('#app [role=button]')]
        .find(e => /^[A-Z]{2}\\s*\\+\\d{1,4}$/.test((e.innerText || '').trim()));
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {code: (el.innerText.match(/\\+(\\d+)/) || [])[1] || null,
            x: r.x + r.width / 2, y: r.y + r.height / 2};
}"""

# Options of the open country listbox → [{code, name, x, y}].
_COUNTRY_OPTIONS_JS = """() => [...document.querySelectorAll('#app [role=option]')].map(e => {
    const t = (e.innerText || '').trim();
    const r = e.getBoundingClientRect();
    return {code: (t.match(/\\+(\\d+)\\s*$/) || [])[1] || null, name: t.split('\\n')[0],
            x: r.x + r.width / 2, y: r.y + r.height / 2};
})"""

# What WA says under the phone field: "ok" (está en WhatsApp), "not_on_wa",
# "invalid", or null while it is still checking.
_CONTACT_PHONE_STATE_JS = """() => {
    // Only the form's own text — a chat on screen could say "está en WhatsApp".
    let box = document.querySelector('#app input[aria-label="Número de teléfono"]');
    while (box && !/Sincronizar|Sync/i.test(box.innerText || '')) box = box.parentElement;
    const t = box?.innerText || '';
    // \\b: "Este número de teléfono está en WhatsApp" contains "no está"
    // inside "teléfono" — that misread RENAPER's valid number as not on WA.
    if (/\\bno está en WhatsApp|is not on WhatsApp/i.test(t)) return 'not_on_wa';
    if (/está en WhatsApp|is on WhatsApp/i.test(t)) return 'ok';
    if (/número de teléfono válido|valid phone number/i.test(t)) return 'invalid';
    return null;
}"""


class ContactNotFound(RuntimeError):
    """WA's search found no chat/contact for the query."""


def _result_matches(query: str, row: dict) -> bool:
    """Whether search result ROW is what QUERY refers to.

    By name: the row's own name must contain the query (see _name_matches).
    By phone: WA finds the contact by its number but shows its NAME — your
    own number comes back as "José Tabuyo (Tú)", with no digits in it
    (2026-11-01, `wavi send default "+54 9 11 5561 2767"` failed with
    "ninguno tiene ese nombre"). So a phone query accepts the row as long
    as it is a chat or a contact: never a hit in the "Mensajes" section (a
    chat whose message merely contains the number) nor a shared group.
    """
    if _name_matches(query, row.get("name") or ""):
        return True
    digits = _phone_digits(query)
    if digits is None:
        return False
    if (row.get("section") or "").lower() in _NOT_A_CHAT_SECTIONS:
        return False
    subtitle = row.get("subtitle") or ""
    if _SHARED_GROUP_RE.search(subtitle):
        return False
    # A row that shows a number (an unsaved contact) must show THIS one.
    shown = re.sub(r"\D", "", subtitle) if _PHONE_QUERY_RE.match(subtitle.strip() or "x") else ""
    return not shown or shown.endswith(digits[-8:]) or digits.endswith(shown[-8:])


def _close_foreign_tabs(port: int) -> list[str]:
    """Close every tab of the session's Chrome that isn't WhatsApp; return
    their URLs.

    wavi's Chrome is the same Google Chrome.app the user browses with, so
    macOS hands it links other apps open (`open URL`, a link tapped in
    another app, Claude Code's artifact previews): they land in this hidden
    browser, never seen, and pile up until CDP stops answering (2026-11-17:
    claude.ai, a LAN page and x.com tabs; connect timed out). Done over
    plain HTTP, before connect_over_cdp, because that is the call they hang.
    Any failure leaves things as they were.
    """
    import json
    import sys
    import urllib.request

    base = f"http://localhost:{port}/json"
    try:
        with urllib.request.urlopen(f"{base}/list", timeout=5) as r:
            targets = json.load(r)
    except Exception:
        return []
    pages = [t for t in targets if t.get("type") == "page"]
    foreign = [
        t for t in pages
        if not (t.get("url") or "").startswith(("https://web.whatsapp.com", "about:blank"))
    ]
    if len(foreign) == len(pages):
        return []   # never leave Chrome without a single tab
    closed = []
    for t in foreign:
        try:
            req = urllib.request.Request(f"{base}/close/{t['id']}", method="PUT")
            urllib.request.urlopen(req, timeout=5).close()
            closed.append(t.get("url") or "")
        except Exception:
            continue
    for url in closed:
        print(f"[wavi] cerré una pestaña ajena en el Chrome de wavi (la abrió otra app): {url}",
              file=sys.stderr)
    return closed


def _is_process_alive(pid: int) -> bool:
    try:
        import os
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


class WASession:
    """
    Connects to a long-lived Chrome daemon started by 'wavi connect'.

    Playwright connects for each operation and disconnects without killing
    Chrome.  Use stop_daemon() only when you intentionally want to end
    the session.

    Usage::

        session = WASession("data/sessions/default")
        await session.connect()           # connects to running daemon
        await session.navigate_to_contact("Luis Perez")
        shot = await session.screenshot()
        blobs = await session.drain_blobs()
        await session.close()             # disconnects — Chrome stays alive
    """

    from wavi.vision import HEADER_PX as HEADER_Y
    from wavi.vision import SIDEBAR_PX as SIDEBAR_X

    SEARCH_X       = 317
    SEARCH_Y       = 80

    _AUTHED_SEL = "[data-testid='chat-list'], #side, input[role='textbox']"

    def __init__(
        self,
        profile_dir: str | Path,
        headless: bool = True,
        chrome_path: Path | None = None,
    ):
        self.profile_dir   = Path(profile_dir)
        self.headless      = headless
        self.chrome_path   = Path(chrome_path) if chrome_path else REAL_CHROME
        self._pw           = None
        self._browser      = None
        self._context      = None
        self._page         = None
        self._chrome_proc  = None  # set only when WE started Chrome
        self._port: int    = self._load_port()

    # ── Daemon helpers ────────────────────────────────────────────────────────

    def _save_pid(self, pid: int) -> None:
        (self.profile_dir / PID_FILE).write_text(str(pid))

    def _load_pid(self) -> int | None:
        try:
            return int((self.profile_dir / PID_FILE).read_text().strip())
        except Exception:
            return None

    def _load_port(self) -> int:
        try:
            return int((self.profile_dir / PORT_FILE).read_text().strip())
        except Exception:
            return CDP_PORT  # fallback for old sessions

    def daemon_alive(self) -> bool:
        pid = self._load_pid()
        return pid is not None and _is_process_alive(pid)

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def connect(self) -> str:
        """
        Connect to the running Chrome daemon.  If no daemon is alive, starts
        a headless Chrome (fallback for 'wavi status').

        Returns "restored" if session is authenticated, "qr_needed" otherwise.
        """
        from playwright.async_api import async_playwright
        self._pw = await async_playwright().start()

        # Try to connect to existing daemon first. A busy Chrome (WA decrypting
        # a big file, many tabs) can take longer than 5s to answer CDP: wait
        # for it rather than fall through, because the fallback below kills
        # whatever holds the port — real case 2026-10-21: a slow answer
        # replaced the visible daemon with a headless Chrome.
        pid = self._load_pid()
        if pid and _is_process_alive(pid):
            import sys
            _close_foreign_tabs(self._port)
            for timeout in CDP_CONNECT_TIMEOUTS_MS:
                try:
                    self._browser = await self._pw.chromium.connect_over_cdp(
                        f"http://localhost:{self._port}", timeout=timeout
                    )
                    return await self._setup_page()
                except Exception as e:
                    if not _port_listening(self._port):
                        print(f"⚠️  Daemon PID {pid} sin Chrome en el puerto {self._port} — "
                              f"se reemplaza.", file=sys.stderr)
                        break
                    print(f"⚠️  Daemon vivo (PID {pid}) pero CDP no responde en {timeout // 1000}s: {e}",
                          file=sys.stderr)
            else:
                await self._pw.stop()
                self._pw = None
                raise RuntimeError(
                    f"Chrome de la sesión (PID {pid}, puerto {self._port}) está vivo pero no "
                    f"responde — no se tocó nada. Reintentá en un rato o probá 'wavi reload'."
                )

        # A session that doesn't exist (dangling alias, wrong path) has no
        # port file → CDP_PORT, which may be another session's live daemon:
        # the fallback below would kill it and open an empty profile. Real
        # case 2026-10-08: a wrong relative path killed the default daemon.
        if not self.profile_dir.is_dir():
            await self._pw.stop()
            self._pw = None
            raise RuntimeError(
                f"La sesión no existe: {self.profile_dir} — no se abrió nada. "
                f"Revisá 'wavi alias list' o creala con 'wavi connect'."
            )

        # No daemon: start headless Chrome (status/run without a prior connect)
        import sys
        print("⚠️  No daemon detectado — abriendo Chrome en fallback headless...", file=sys.stderr)

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        _kill_port(self._port)
        (self.profile_dir / "SingletonLock").unlink(missing_ok=True)

        args = [
            str(self.chrome_path),
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={self._port}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            f"--user-agent={_UA}",
        ]
        # ADR-002: --force-device-scale-factor=1 ensures window-size maps 1:1 to
        # CSS pixels on macOS Retina (otherwise DPR=2 halves the effective viewport).
        args += ["--headless=new", f"--window-size={WINDOW_W},{WINDOW_H}",
                 "--force-device-scale-factor=1",
                 "--mute-audio"]  # prevent audio reaching speakers during blob capture

        self._chrome_proc = subprocess.Popen(
            ["arch", "-arm64"] + args + ["about:blank"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._save_pid(self._chrome_proc.pid)

        for _ in range(30):
            try:
                self._browser = await self._pw.chromium.connect_over_cdp(
                    f"http://localhost:{self._port}", timeout=1_000
                )
                break
            except Exception:
                await asyncio.sleep(1)
        else:
            self._chrome_proc.terminate()
            raise RuntimeError(f"Chrome did not expose CDP on port {self._port}")

        return await self._setup_page()

    async def _setup_page(self) -> str:
        """Attach init scripts, get/navigate page, return auth status."""
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else await self._browser.new_context()

        # DISABLED: grant_permissions([]) was causing WA Web to go white on CDP attach
        # await self._context.grant_permissions([])

        # DISABLED: navigator.webdriver modification was breaking WA Web theme/styling
        # await self._context.add_init_script(
        #     "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        # )
        # DISABLED: _BLOB_INIT_SCRIPT modifies HTMLMediaElement.prototype, breaking WA Web styling
        # await self._context.add_init_script(_BLOB_INIT_SCRIPT)

        pages = self._context.pages
        # Close all pages except the first one (prevent restored tabs)
        for page in pages[1:]:
            await page.close()

        self._page = pages[0] if pages else await self._context.new_page()
        # DISABLED: bring_to_front() triggers visibility events that WA detects
        # await self._page.bring_to_front()

        if WA_URL not in self._page.url:
            if self.headless:
                # Set viewport BEFORE loading WA so it mounts at the right size.
                # Safe here: WA is not yet running, no resize event will be triggered.
                await self._page.set_viewport_size({"width": WINDOW_W, "height": WINDOW_H})
            await self._page.goto(WA_URL, wait_until="domcontentloaded", timeout=30_000)

        QR = "[data-testid='qrcode'], div[data-ref], canvas"
        try:
            await self._page.wait_for_selector(f"{self._AUTHED_SEL}, {QR}", timeout=60_000)
        except Exception:
            return "timeout"

        if await self._page.query_selector(self._AUTHED_SEL):
            return "restored"
        return "qr_needed"

    async def wait_for_auth(self, timeout_s: int = 120) -> bool:
        try:
            await self._page.wait_for_selector(self._AUTHED_SEL, timeout=timeout_s * 1000)
            return True
        except Exception:
            return False

    async def close(self) -> None:
        """
        Disconnect Playwright from Chrome — does NOT kill the Chrome process.
        Chrome keeps running as a daemon so the WA session stays alive.
        """
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        # Intentionally NOT terminating _chrome_proc here.

    async def stop_daemon(self) -> None:
        """
        Gracefully shut down the Chrome daemon.
        Navigates to about:blank first so WA can flush IndexedDB before exit.
        """
        if self._page:
            try:
                await self._page.goto("about:blank", timeout=5_000)
                await asyncio.sleep(2)
            except Exception:
                pass

        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()

        # Load PID if we didn't start Chrome ourselves
        pid = self._load_pid()
        if pid and _is_process_alive(pid):
            import os
            import signal
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):  # wait up to 10s for clean exit
                await asyncio.sleep(0.5)
                if not _is_process_alive(pid):
                    break
            else:
                os.kill(pid, signal.SIGKILL)

        (self.profile_dir / "SingletonLock").unlink(missing_ok=True)
        (self.profile_dir / PID_FILE).unlink(missing_ok=True)
        (self.profile_dir / PORT_FILE).unlink(missing_ok=True)

    # ── Navigation ────────────────────────────────────────────────────────────

    async def _debug_screenshot(self, tag: str) -> Path | None:
        import time as _time
        debug_dir = self.profile_dir / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        shot_path = debug_dir / f"{tag}_{int(_time.time())}.png"
        try:
            await self._page.screenshot(path=str(shot_path))
            return shot_path
        except Exception:
            return None

    async def search_contacts(self, query: str, *, wait_results_ms: int = 5_000) -> list[dict]:
        """Type QUERY into the search box and return every distinct result
        row ({name, subtitle, x, y}) — chats, saved contacts, and unsaved
        numbers alike. Returns [] if nothing showed up within the timeout
        (e.g. a freshly-linked session still syncing its chat list — see
        navigate_to_contact's refresh-and-retry)."""
        await self._reset_chat_filter()
        # Click en el cuadro de búsqueda por coordenadas (ADR-001: sin locator)
        await self._page.mouse.click(self.SEARCH_X, self.SEARCH_Y)
        await self._page.wait_for_timeout(300)

        # Never type unless focus is IN the search input: otherwise Cmd+A/
        # Delete would wipe the open chat's draft and the query would land in
        # its compose box.
        if not await self._page.evaluate(_FOCUS_IN_SEARCH_JS):
            await self._page.wait_for_timeout(700)
            await self._page.mouse.click(self.SEARCH_X, self.SEARCH_Y)
            await self._page.wait_for_timeout(300)
            if not await self._page.evaluate(_FOCUS_IN_SEARCH_JS):
                shot_path = await self._debug_screenshot("search_focus_lost")
                raise RuntimeError(
                    "El click en el buscador no tomó el foco — no se escribió "
                    "nada para no dejar texto en el chat abierto. "
                    f"Ver captura: {shot_path}"
                )
        compose_before = await self._page.evaluate(_COMPOSE_RAW_TEXT_JS) or ""

        # Limpiar: seleccionar todo y borrar (Mac: Cmd+A, Windows: Ctrl+A)
        import sys as _sys
        _select_all = "Meta+a" if _sys.platform == "darwin" else "Control+a"
        await self._page.keyboard.press(_select_all)
        await self._page.wait_for_timeout(100)
        await self._page.keyboard.press("Delete")
        await self._page.wait_for_timeout(200)

        # Escribir el contacto con delays realistas — re-checking focus right
        # before, since WA can still steal it after the clear.
        if not await self._page.evaluate(_FOCUS_IN_SEARCH_JS):
            raise RuntimeError("El buscador perdió el foco antes de escribir — no se escribió nada")
        await self._page.keyboard.type(query, delay=40)
        await self._check_query_not_in_compose(query, compose_before)

        try:
            await self._page.wait_for_selector(
                _RESULT_ROW_SEL, timeout=wait_results_ms
            )
        except Exception:
            return []
        await self._page.wait_for_timeout(400)
        return await self._page.evaluate(_SEARCH_RESULTS_JS)

    async def _reset_chat_filter(self) -> None:
        """Put the chat-list filter back on "Todos" if another one
        ("Favoritos", "No leídos", "Grupos"...) was left selected: it would
        hide the chat being searched for."""
        tab = await self._page.evaluate(_CHAT_FILTER_TO_RESET_JS)
        if not tab:
            return
        import sys as _sys
        print(f"[wavi] filtro '{tab.get('was')}' activo en la lista de chats — vuelvo a 'Todos'",
              file=_sys.stderr)
        await self._page.mouse.click(tab["x"], tab["y"])
        await self._page.wait_for_timeout(500)

    async def _check_query_not_in_compose(self, query: str, before: str) -> None:
        """If focus was stolen mid-typing, (part of) QUERY sits in the open
        chat's compose box. When that box was empty before, what's there now is
        only ours: clear it. Either way raise — the search didn't happen."""
        import sys as _sys
        after = await self._page.evaluate(_COMPOSE_RAW_TEXT_JS) or ""
        if after.strip() == before.strip():
            return
        leaked = after.strip()
        if not before.strip() and leaked and leaked in query:
            info = await self._page.evaluate(_FIND_COMPOSE_INPUT_JS)
            if info.get("found"):
                await self._page.mouse.click(info["x"], info["y"])
                await self._page.wait_for_timeout(300)
                if await self._page.evaluate(_FOCUS_IN_COMPOSE_JS):
                    _select_all = "Meta+a" if _sys.platform == "darwin" else "Control+a"
                    await self._page.keyboard.press(_select_all)
                    await self._page.keyboard.press("Delete")
                    await self._page.wait_for_timeout(300)
            if await self._page.evaluate(_CHECK_COMPOSE_EMPTY_JS):
                raise RuntimeError(
                    f"WhatsApp movió el foco al chat abierto mientras se buscaba "
                    f"'{query}' — se borró lo que quedó en su caja; reintentá."
                )
        raise RuntimeError(
            f"La búsqueda de '{query}' dejó texto en la caja del chat abierto "
            f"({leaked[:60]!r}) — revisalo con 'wavi draft show'."
        )

    async def open_search_result(
        self, x: int, y: int, expected_name: str | None = None
    ) -> bool:
        """Click a result row (coordinates from search_contacts) and verify
        a real conversation ended up open — never assume success from the
        click alone.

        A conversation panel being present is NOT enough: if some other chat
        was already open (the previous capture's), a click that silently
        misses (list re-render, an incoming-call popup stealing the event —
        real case 2026-09-24, a whole capture landed under the wrong
        contact's folder) leaves that stale chat on screen and the panel
        check passes anyway. When EXPECTED_NAME is given, the open chat's
        header title must actually match it.
        """
        await self._page.mouse.click(x, y)
        try:
            await self._page.wait_for_selector(
                "[data-testid='conversation-panel-messages']", timeout=15_000
            )
        except Exception:
            return False
        await self._page.wait_for_timeout(1500)
        if expected_name is None:
            return True
        lines = await self.open_chat_header_lines()
        # The name is the first or second line (initials avatar first when
        # the contact has no photo) — never the status line below it.
        if any(_name_matches(expected_name, ln) for ln in lines[:2]):
            return True
        import sys
        print(
            f"[wavi] open_search_result: header shows {_header_title(lines)!r}, expected "
            f"{expected_name!r} — click did not open the chat", file=sys.stderr,
        )
        return False

    async def open_chat_header_lines(self) -> list[str]:
        """Non-empty lines of `#main header` (avatar initials, name, status
        line...), or [] if no chat is open."""
        try:
            text = await self._page.evaluate(
                "() => document.querySelector('#main header')?.innerText || null"
            )
        except Exception:
            return []
        return [ln.strip() for ln in (text or "").split("\n") if ln.strip()]

    async def open_chat_title(self) -> str | None:
        """Display name in the header of the currently open chat, or None if
        no chat is open. A contact without a profile photo gets an initials
        avatar ("LC") that comes first in the header text — skipped so the
        name itself is returned (TechVentas 2026-10-15, "Lucas Campos (1109)"
        verified as "LC")."""
        return _header_title(await self.open_chat_header_lines())

    async def _resolve_contact(self, contact: str, pick: int | None = None) -> dict:
        """Find CONTACT's chat/entry, disambiguating with a human when more
        than one distinct match exists rather than guessing which one they
        meant — the same display name can legitimately belong to an
        existing chat AND one or more unrelated saved/unsaved contacts.
        See docs/adr/ADR-010-contact-disambiguation.md.

        PICK (1-based) selects an option non-interactively — for scripts/
        agents that already know which index they want (e.g. from a prior
        failed call's printed list), without needing a TTY.

        Never returns a wrong contact silently: raises RuntimeError if
        nothing matches (even after refreshing the contact list) or if
        disambiguation is needed but no human/PICK is available to resolve it.
        """
        import sys as _sys

        candidates = await self.search_contacts(contact)
        if not candidates:
            # Refresh: forcing the "New chat" panel open makes WA sync/render
            # its full contact list, surfacing entries the sidebar search
            # may not have indexed yet (e.g. right after a fresh QR link).
            try:
                await self.navigate_to_new_chat()
                await self.close_new_chat()
            except Exception:
                pass
            candidates = await self.search_contacts(contact, wait_results_ms=15_000)

        if not candidates:
            shot_path = await self._debug_screenshot("no_contact_found")
            raise ContactNotFound(
                f"No se encontró ningún chat/contacto que coincida con "
                f"'{contact}', ni siquiera después de actualizar la lista "
                f"de contactos. Ver captura: {shot_path}"
            )

        # WA's search also returns rows from unrelated "shared groups" (a
        # group whose OWN name doesn't match at all, just because CONTACT is
        # a member) — e.g. searching "Rodolfo Prado" surfacing "Blanca y sus
        # pollitos". Keep only rows whose own name actually matches the
        # query; never present those as if they were "Rodolfo Prado".
        matching = [c for c in candidates if _result_matches(contact, c)]
        if not matching:
            shot_path = await self._debug_screenshot("no_contact_found")
            raise ContactNotFound(
                f"WA devolvió resultados para '{contact}' pero ninguno tiene "
                f"ese nombre (probablemente grupos compartidos sin relación). "
                f"Ver captura: {shot_path}"
            )

        seen: set[tuple[str, str]] = set()
        unique: list[dict] = []
        for c in matching:
            key = (c["name"], c["subtitle"])
            if key in seen:
                continue
            seen.add(key)
            unique.append(c)

        # Real chats (have a last-activity time) ahead of bare contacts
        # that were never messaged — WA already orders actual chats by
        # recency, so a stable sort preserves that ordering within each group.
        unique.sort(key=lambda c: 0 if c.get("last_activity") else 1)

        if pick is not None:
            if not (1 <= pick <= len(unique)):
                raise RuntimeError(
                    f"--pick {pick} está fuera de rango — hay {len(unique)} "
                    f"coincidencia(s) para '{contact}'."
                )
            chosen = unique[pick - 1]
        elif len(unique) == 1:
            chosen = unique[0]
        else:
            import click as _click
            if not _sys.stdin.isatty():
                lines = "\n".join(
                    f"  [{i}] {c['name']}" + (f" — {c['subtitle']}" if c["subtitle"] else "")
                    for i, c in enumerate(unique, 1)
                )
                raise RuntimeError(
                    f"Hay {len(unique)} coincidencias para '{contact}' y no hay "
                    f"una terminal interactiva para preguntar cuál. Pasá "
                    f"--pick <n> con el número de la lista, o sé más "
                    f"específico (ej. incluí el número de teléfono):\n{lines}"
                )
            _click.echo(f"\nHay {len(unique)} coincidencias para '{contact}' — elegí una:\n")
            for i, c in enumerate(unique, 1):
                detail = f" — {c['subtitle']}" if c["subtitle"] else ""
                _click.echo(f"  [{i}] {c['name']}{detail}")
            choice = _click.prompt("\nNúmero", type=_click.IntRange(1, len(unique)))
            chosen = unique[choice - 1]

        detail = f" — {chosen['subtitle']}" if chosen["subtitle"] else ""
        print(f"[wavi] Contacto confirmado: {chosen['name']}{detail}", file=_sys.stderr)
        return chosen

    async def open_chat_by_phone(self, phone: str, *, timeout_ms: int = 60_000) -> None:
        """Open the chat with PHONE even when it is not a saved contact and
        has no chat yet — WA's search finds nothing for such a number (real
        case 2026-11-24, RENAPER's official line +54 9 11 5126-1789).

        Loads web.whatsapp.com/send?phone=<digits> (no `text` param: nothing
        is ever pre-typed). That is a full page load, so it goes through the
        same safe path as `wavi reload`: about:blank first to let WA flush
        IndexedDB, never Page.reload. Raises RuntimeError if WA says the
        number has no WhatsApp or no chat opens.
        """
        import sys as _sys
        digits = _phone_digits(phone)
        if digits is None:
            raise RuntimeError(f"'{phone}' no es un número de teléfono")
        print(f"[wavi] '{phone}' no está en contactos ni chats — abro el chat por número "
              f"(web.whatsapp.com/send?phone={digits})", file=_sys.stderr)
        await self._page.goto("about:blank", timeout=8_000)
        await self._page.wait_for_timeout(3_000)
        await self._page.goto(f"{WA_URL}send?phone={digits}",
                              wait_until="domcontentloaded", timeout=30_000)
        found = None
        for _ in range(timeout_ms // 500):
            try:
                found = await self._page.evaluate(_SEND_PHONE_OUTCOME_JS)
            except Exception:
                found = None  # context swapped mid-load — keep polling
            if found:
                break
            await self._page.wait_for_timeout(500)
        if found == "chat":
            await self._page.wait_for_timeout(1_500)
            return
        shot_path = await self._debug_screenshot("open_by_phone_failed")
        if found == "invalid":
            raise RuntimeError(
                f"WhatsApp dice que {phone} no es válido / no tiene WhatsApp. "
                f"Ver captura: {shot_path}"
            )
        if found == "qr":
            raise RuntimeError(f"Al recargar WA pidió QR — sesión no autenticada. Ver captura: {shot_path}")
        raise RuntimeError(f"No se abrió el chat con {phone}. Ver captura: {shot_path}")

    async def navigate_to_contact(self, contact: str, pick: int | None = None) -> None:
        try:
            chosen = await self._resolve_contact(contact, pick=pick)
        except ContactNotFound:
            if _phone_digits(contact) is None:
                raise
            await self.open_chat_by_phone(contact)
            await self._settle_open_chat()
            return

        opened = await self.open_search_result(
            chosen["x"], chosen["y"], expected_name=chosen["name"]
        )
        if not opened:
            # The row's coordinates could have shifted (list re-rendered) —
            # resolve and click once more before giving up.
            chosen = await self._resolve_contact(contact, pick=pick)
            opened = await self.open_search_result(
                chosen["x"], chosen["y"], expected_name=chosen["name"]
            )

        if not opened:
            shot_path = await self._debug_screenshot("navigate_failed")
            import sys
            print(
                f"[wavi] navigate_to_contact: no se pudo abrir el chat con "
                f"'{contact}' — screenshot: {shot_path}", file=sys.stderr,
            )
            raise RuntimeError(
                f"No se pudo abrir el chat con '{contact}'. "
                f"Ver captura de debug: {shot_path}"
            )
        await self._settle_open_chat()

    async def _settle_open_chat(self) -> None:
        # WA prepends older messages above the anchor after loading, which shifts the
        # scroll position up. Try the WA "scroll to bottom" button first — it triggers
        # WA's own virtualizer to render the latest messages. Fall back to DOM scrollTop.
        # After a prior full-sync-enhanced the virtualizer may restore the old (top) position,
        # so we verify scrollTop actually reached the bottom and retry up to 5 times.
        await self.close_side_drawer()
        clicked = await self._page.evaluate(_CLICK_SCROLL_BOTTOM_BTN_JS)
        await self._page.wait_for_timeout(600)
        if not clicked:
            await self._page.evaluate(_SCROLL_DOWN_JS, 999_999)
        await self._page.wait_for_timeout(800)

        for _attempt in range(5):
            state = await self.get_chat_scroll_state()
            if not state:
                break  # container not found (e.g. test env) — stop retrying
            slack = state["scrollHeight"] - state["scrollTop"] - state["clientHeight"]
            if slack <= 50:
                break  # confirmed at bottom
            # Not at bottom yet — prefer WA's own button, fall back to DOM
            clicked = await self._page.evaluate(_CLICK_SCROLL_BOTTOM_BTN_JS)
            await self._page.wait_for_timeout(600 if clicked else 200)
            if not clicked:
                await self._page.evaluate(_SCROLL_DOWN_JS, 999_999)
            await self._page.wait_for_timeout(500)
        else:
            import sys
            print("[wavi] ⚠️  navigate_to_contact: could not confirm bottom after 5 retries", file=sys.stderr)

        await self.detect_date_order()

    async def detect_date_order(self) -> bool | None:
        """Set the process-wide numeric date order (vision.set_date_order)
        from WA's UI language and the dates visible in the open chat.
        Returns day_first, or None when the page gave nothing to go on."""
        from wavi.vision import infer_day_first, set_date_order
        try:
            info = await self._page.evaluate(_DATE_ORDER_SIGNALS_JS)
        except Exception:
            return None  # best-effort: never let it break opening a chat
        if not isinstance(info, dict):
            return None
        day_first = infer_day_first(info.get("lang"), info.get("dates") or [])
        set_date_order(day_first)
        return day_first

    # ── Screenshot ────────────────────────────────────────────────────────────

    async def screenshot(self) -> bytes:
        return await self._page.screenshot(type="png", full_page=False)

    async def screenshot_to_file(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(await self.screenshot())
        return out

    # ── Interaction ───────────────────────────────────────────────────────────

    async def click(self, crop_x: int, crop_y: int, wait_ms: int = 2000) -> None:
        vx = crop_x + self.SIDEBAR_X
        vy = crop_y + self.HEADER_Y
        await self._page.mouse.click(vx, vy)
        if wait_ms:
            await self._page.wait_for_timeout(wait_ms)

    async def eval(self, js: str):
        return await self._page.evaluate(js)

    # ── Audio blob capture ────────────────────────────────────────────────────

    async def install_blob_monitor(self) -> None:
        """Inject blob URL monitor into the already-running page (lazy, safe post-load)."""
        await self._page.evaluate(_BLOB_INIT_SCRIPT)

    async def get_dpr(self) -> float:
        """Return the page's devicePixelRatio (e.g. 2.0 on Retina)."""
        return await self._page.evaluate("() => window.devicePixelRatio")

    async def reset_blobs(self) -> None:
        await self._page.evaluate(
            "() => { window.__wavi_blobs = []; window.__wavi_seen = new Set(); }"
        )

    async def drain_blobs(self) -> list[dict]:
        return await self._page.evaluate(_DRAIN_JS)

    async def fetch_blob(self, blob_url: str) -> bytes | None:
        b64 = await self._page.evaluate(_FETCH_BLOB_JS, blob_url)
        if b64:
            return base64.b64decode(b64)
        return None

    # ── Scroll helpers ────────────────────────────────────────────────────────

    async def scroll_chat_up(self, css_pixels: int = 1800) -> None:
        """Scroll chat up by css_pixels via direct DOM scrollTop manipulation."""
        await self._page.evaluate(_SCROLL_UP_JS, css_pixels)

    async def scroll_chat_down(self, css_pixels: int = 300) -> None:
        """Scroll chat down by css_pixels via direct DOM scrollTop manipulation."""
        await self._page.evaluate(_SCROLL_DOWN_JS, css_pixels)

    async def open_read_more(self, x: int, y: int) -> None:
        """Click the «Leer más» link at X, Y and keep what was below it in
        place. The opened message grows downwards: the newest one ended up
        under the compose bar — 'wavi get' missed what followed it
        (DataLake 2026-11-04) and 'wavi edit' right-clicked its last line
        under the bar, got no 'Editar' and gave up (DataLake 2026-11-13).
        Scrolling by the growth makes it grow upwards instead."""
        before = await self.get_chat_scroll_state()
        await self._page.mouse.click(x, y)
        await self._page.mouse.move(5, 5)
        await self._page.wait_for_timeout(800)
        await self.close_side_drawer()
        after = await self.get_chat_scroll_state()
        if before and after and after["scrollHeight"] > before["scrollHeight"]:
            await self.scroll_chat_down(after["scrollHeight"] - before["scrollHeight"])
            await self._page.wait_for_timeout(600)

    async def close_side_drawer(self) -> bool:
        """Close a contact/group info panel left open over the chat (WA
        keeps it open across chats and, in a narrow window, it hides the
        messages: 'wavi get' read 0 of them — DataLake 2026-11-05).
        Escape closes the panel; it is only pressed when one is open,
        as in a bare chat Escape closes the chat itself."""
        try:
            is_open = await self._page.evaluate(_SIDE_DRAWER_OPEN_JS)
        except Exception:
            return False
        if is_open is not True:
            return False
        import sys
        print("[wavi] cerrando el panel de info que tapaba el chat", file=sys.stderr)
        await self._page.keyboard.press("Escape")
        await self._page.wait_for_timeout(800)
        return True

    async def _open_group_info(self) -> dict:
        """Open the info drawer of the chat on screen (click its header) and
        return the members state; raise if it isn't a group."""
        state = await self._page.evaluate(_MEMBERS_STATE_JS)
        if state is None:
            box = await self._page.evaluate(
                "() => { const h = document.querySelector('#main header');"
                " if (!h) return null; const r = h.getBoundingClientRect();"
                " return [r.left + r.width * 0.3, r.top + r.height / 2]; }"
            )
            if not box:
                raise RuntimeError("No hay un chat abierto.")
            await self._page.mouse.click(*box)
            for _ in range(10):
                await self._page.wait_for_timeout(500)
                state = await self._page.evaluate(_MEMBERS_STATE_JS)
                if state:
                    break
        if not state:
            await self.close_side_drawer()
            raise RuntimeError("El chat abierto no es un grupo (no hay lista de miembros).")
        return state

    async def _collect_member_rows(self) -> tuple[int | None, list[list[str]]]:
        """Expand "N más" and scroll the drawer top to bottom, collecting
        every member row's lines once (WA may virtualize long lists)."""
        state = await self._open_group_info()
        if state.get("more"):
            await self._page.evaluate(_MEMBERS_EXPAND_JS)
            await self._page.wait_for_timeout(1200)
        await self._page.evaluate(_MEMBERS_SCROLL_JS, None)
        await self._page.wait_for_timeout(400)
        seen: dict[str, list[str]] = {}
        stale = 0
        for _ in range(400):
            state = await self._page.evaluate(_MEMBERS_STATE_JS) or {}
            before = len(seen)
            for row in state.get("rows", []):
                seen.setdefault("\n".join(row["lines"]), row["lines"])
            if state.get("more"):
                await self._page.evaluate(_MEMBERS_EXPAND_JS)
                await self._page.wait_for_timeout(1200)
                continue
            moved = await self._page.evaluate(_MEMBERS_SCROLL_JS, 600)
            await self._page.wait_for_timeout(350)
            if not moved or moved["after"] == moved["before"]:
                stale += 1 if len(seen) == before else 0
                if stale >= 2 or not moved:
                    break
        return state.get("count"), list(seen.values())

    async def _member_phone(self, key: str) -> str | None:
        """Open one member's "Info. del contacto" (row KEY = its lines
        joined by \\n), read the phone, go back to the group info."""
        pt = None
        for attempt in range(60):
            pt = await self._page.evaluate(_MEMBER_ROW_CENTER_JS, key)
            if pt:
                break
            if await self._page.evaluate(_MEMBERS_EXPAND_JS):
                await self._page.wait_for_timeout(1200)
                continue
            if attempt == 0:
                await self._page.evaluate(_MEMBERS_SCROLL_JS, None)
            else:
                moved = await self._page.evaluate(_MEMBERS_SCROLL_JS, 600)
                if not moved or moved["after"] == moved["before"]:
                    return None
            await self._page.wait_for_timeout(350)
        if not pt:
            return None
        await self._page.wait_for_timeout(300)
        pt = await self._page.evaluate(_MEMBER_ROW_CENTER_JS, key) or pt
        await self._page.mouse.click(*pt)
        phone = None
        for _ in range(8):
            await self._page.wait_for_timeout(400)
            phone = _phone_in_lines(await self._page.evaluate(_CONTACT_DRAWER_LINES_JS))
            if phone:
                break
        # Back to the group info: Escape leaves the contact drawer; check
        # the members list is there again before the next row.
        await self._page.keyboard.press("Escape")
        for _ in range(6):
            await self._page.wait_for_timeout(400)
            if await self._page.evaluate(_MEMBERS_STATE_JS):
                break
        return phone

    async def group_members(self, *, numbers: bool = True, progress=None) -> dict:
        """Members of the group chat on screen: {count, members:[{name,
        phone, saved, admin, self, status}]}. Unsaved members' phones come
        from the list itself; with NUMBERS, saved contacts' phones are read
        from each one's "Info. del contacto" (one click per member). Leaves
        the info drawer closed. Reads only: nothing is sent or changed."""
        count, rows = await self._collect_member_rows()
        members = [_parse_member_row(lines) for lines in rows]
        if numbers:
            todo = [i for i, m in enumerate(members) if not m["phone"] and not m["self"]]
            for n, i in enumerate(todo, 1):
                if progress:
                    progress(n, len(todo), members[i]["name"])
                members[i]["phone"] = await self._member_phone("\n".join(rows[i]))
        await self.close_side_drawer()
        return {"count": count, "members": members}

    async def get_chat_scroll_state(self) -> dict | None:
        """Return {scrollTop, scrollHeight, clientHeight} of the chat container, or None."""
        return await self._page.evaluate(_CHAT_SCROLL_JS)

    async def get_visible_message_ids(self) -> list[dict]:
        """Return [{id, vy}] of visible WA messages by DOM data-id (viewport CSS coords)."""
        return await self._page.evaluate(_GET_VISIBLE_MSG_IDS_JS)

    async def is_chat_at_top(self) -> bool:
        """Return True if the chat scroll container is at the top (scrollTop < 20)."""
        state = await self.get_chat_scroll_state()
        return state is not None and state["scrollTop"] < 20

    async def click_load_older_if_present(self) -> str | None:
        """Click the 'load older messages from phone' pill if visible.

        WA Web shows this pill at the top of a chat when there are messages on
        the phone that haven't been synced to the web client yet. Clicking it
        triggers a sync and reveals older messages.

        Returns the pill's text if clicked, None if not found.
        """
        return await self._page.evaluate("""
            () => {
                const KEYWORDS = [
                    'anteriores', 'older messages', 'obtener mensajes',
                    'load older', 'clic aquí', 'click here',
                ];
                // Walk all visible elements; prefer smaller containers over body/html.
                const candidates = document.querySelectorAll(
                    'div[role="button"], span[role="button"], button, [data-testid]'
                );
                for (const el of candidates) {
                    if (!el.offsetParent) continue;   // hidden
                    const text = el.textContent?.toLowerCase() || '';
                    if (KEYWORDS.some(k => text.includes(k)) && text.length < 200) {
                        el.click();
                        return el.textContent.trim();
                    }
                }
                return null;
            }
        """)

    # ── Picking a message (edit / reply) ─────────────────────────────────────
    # Vision-first: the bubbles on screen, their sender, body, quote and a
    # click point come from wavi.vision.read_message_bubbles(); the menu is a
    # right-click and its entry is found by OCR. The DOM path below
    # (_CHAT_MESSAGES_JS + _OPEN_MSG_MENU_JS + menuitem) is a temporary
    # fallback for machines without the OCR helper (vision-first policy,
    # docs/plan-mejoras.md §4.8).

    MESSAGE_SCREENS = 4   # screens to scroll up through looking for a message
    READ_MORE_CLICKS = 3  # "Leer más" links to open per screen

    async def _vision_messages(self) -> list[dict]:
        """Messages visible right now, via a screenshot (oldest first)."""
        import asyncio as _asyncio
        import tempfile as _tempfile

        from wavi import vision
        work = Path(_tempfile.mkdtemp(prefix="wavi_msgs_"))
        shot = await self.screenshot_to_file(work / "chat.png")
        rows = await _asyncio.to_thread(vision.read_message_bubbles, shot, work)
        out = []
        for r in rows:
            if not r["text"] and not r["quoted"]:
                continue
            out.append({**r, "id": r["key"]})
        return out

    async def _find_message(
        self, match: str, *, sender: str | None = None, index: int | None = None,
        own_only: bool = False,
    ) -> dict:
        """Locate one message by vision, scrolling up through at most
        MESSAGE_SCREENS screens. Raises like _locate_message."""
        seen: set[str] = set()      # messages of the pool, over every screen
        for screen in range(self.MESSAGE_SCREENS):
            if screen:
                await self.scroll_chat_up(1400)
                await self._page.wait_for_timeout(1200)
            rows = await self._vision_messages()
            for _expand in range(self.READ_MORE_CLICKS + 1):
                try:
                    return _locate_message(rows, match, sender=sender, index=index,
                                           own_only=own_only)
                except MessageNotFound:
                    pass
                # Long messages show only their start ("… Leer más"): MATCH
                # may be in the hidden rest. Open one and look again.
                cut = next((r for r in reversed(rows) if "more_x" in r
                            and (r.get("own") or not own_only)), None)
                if cut is None or _expand == self.READ_MORE_CLICKS:
                    break
                await self.open_read_more(cut["more_x"], cut["more_y"])
                rows = await self._vision_messages()
            seen.update(_normalize_name(r.get("text") or "")
                        for r in rows if r.get("own") or not own_only)
        kind = "mensaje propio" if own_only else "mensaje"
        of = f" de '{sender}'" if sender else ""
        raise MessageNotFound(
            f"No encontré un {kind}{of} que contenga '{match}' (revisé "
            f"{self.MESSAGE_SCREENS} pantallas hacia arriba: {len(seen)} "
            f"{kind.replace('mensaje', 'mensajes').replace('propio', 'propios')} vistos)."
        )

    async def _open_message_menu_item(self, target: dict, labels: tuple[str, ...]) -> bool:
        """Open TARGET's context menu and click the entry named one of
        LABELS. False (menu closed) when WA doesn't offer it."""
        import asyncio as _asyncio
        import tempfile as _tempfile

        from wavi import vision
        if "click_x" in target:
            x, y = target["click_x"], target["click_y"]
            await self._page.mouse.move(x, y)
            await self._page.wait_for_timeout(400)
            await self._page.mouse.click(x, y, button="right")
            await self._page.wait_for_timeout(800)
            shot = await self.screenshot_to_file(
                Path(_tempfile.mkdtemp(prefix="wavi_menu_")) / "menu.png")
            pos = await _asyncio.to_thread(vision.find_menu_item, shot, labels, (x, y))
            if not pos:
                await self._page.keyboard.press("Escape")
                await self._page.wait_for_timeout(600)   # menu fades out
                return False
            await self._page.mouse.click(*pos)
            return True
        # DOM fallback (no OCR helper on this machine)
        pos = await self._page.evaluate(_MSG_BUBBLE_POS_JS, target["id"])
        if not pos:
            raise RuntimeError("El mensaje dejó de estar en pantalla")
        await self._page.mouse.move(pos["x"], pos["y"])
        await self._page.wait_for_timeout(600)
        if not await self._page.evaluate(_OPEN_MSG_MENU_JS, target["id"]):
            raise RuntimeError("No se encontró el menú de opciones del mensaje")
        await self._page.wait_for_timeout(800)
        if not await self._page.evaluate(_CLICK_MENU_ITEM_JS, list(labels)):
            await self._page.keyboard.press("Escape")
            return False
        return True

    async def _pick_message(self, match: str, **kw) -> dict:
        from wavi import vision
        if vision.vision_available():
            return await self._find_message(match, **kw)
        rows = await self._page.evaluate(_CHAT_MESSAGES_JS)
        return _locate_message(rows, match, **kw)

    MENU_ATTEMPTS = 3

    async def _pick_and_open_menu(
        self, match: str, labels: tuple[str, ...], *, before_open=None, **kw,
    ) -> tuple[dict, bool]:
        """Locate the message MATCH picks and click its menu entry LABELS.

        The chat can move between the screenshot and the right-click —
        incoming messages push it up and the click lands on another bubble
        (DataLake 2026-10-20: 'Editar' "missing" one minute after sending).
        So a missing entry is retried on a fresh locate; only a message found
        at the same spot twice without the entry really lacks it.
        BEFORE_OPEN(target) runs before each right-click (may raise).
        Returns (target, whether the entry was clicked).
        """
        target = await self._pick_message(match, **kw)
        last = None
        for attempt in range(self.MENU_ATTEMPTS):
            if attempt:
                try:
                    target = await self._pick_message(match, **kw)
                except MessageNotFound:
                    break   # keep the first sighting: "not offered" is the real news
            if before_open:
                before_open(target)
            if await self._open_message_menu_item(target, labels):
                return target, True
            spot = (target.get("click_x"), target.get("click_y"))
            if spot == last:
                break
            last = spot
        return target, False

    async def edit_message(
        self, match: str, new_text: str, *, fragment: bool = False, now=None,
    ) -> dict:
        """Edit one of my own messages in the open chat (WA allows it for
        EDIT_WINDOW_MIN minutes after sending).

        MATCH picks the message: an own message whose text contains it
        (accent/case-insensitive). Exactly one must match — zero or several
        raise RuntimeError listing what was seen. With FRAGMENT, NEW_TEXT
        replaces MATCH inside the message; otherwise it replaces the whole
        text. The replacement is done on the editor's own prefilled text (the
        exact message, not OCR), and nothing is changed unless the editor
        ends up holding exactly the intended text.
        """
        import sys as _sys
        from datetime import datetime as _DT

        now = now or _DT.now()

        def _sent_at(target: dict):
            return (_DT.fromisoformat(target["timestamp"]) if target.get("timestamp")
                    else _parse_pre_plain(target.get("pre")))

        def _within_window(target: dict) -> None:
            sent_at = _sent_at(target)
            if sent_at is not None:
                age_min = (now - sent_at).total_seconds() / 60
                if age_min > EDIT_WINDOW_MIN:
                    raise RuntimeError(
                        f"El mensaje se envió a las {sent_at:%H:%M} ({age_min:.0f} min) — "
                        f"WhatsApp solo permite editar durante {EDIT_WINDOW_MIN} min."
                    )

        target, opened = await self._pick_and_open_menu(
            match, ("Editar", "Edit"), before_open=_within_window, own_only=True)
        sent_at = _sent_at(target)
        if not opened:
            when = f" (enviado a las {sent_at:%H:%M})" if sent_at else ""
            raise RuntimeError(
                f"WhatsApp no ofrece 'Editar' para ese mensaje{when} — no se cambió nada."
            )
        await self._page.wait_for_timeout(1200)
        if not await self._page.evaluate(_EDIT_DIALOG_FOCUS_JS):
            await self._page.keyboard.press("Escape")
            raise RuntimeError("El editor del mensaje no tomó el foco — no se cambió nada")

        def _cancel_reason(shown: str | None) -> str:
            return f"el editor muestra {(shown or '')[:60]!r}"

        try:
            # The editor opens prefilled with the exact message: the one
            # source of truth for --fragment, and the proof we opened the
            # message that was asked for.
            original = await self._page.evaluate(_EDIT_DIALOG_TEXT_JS) or ""
            if _normalize_name(match) not in _normalize_name(original):
                raise RuntimeError(
                    f"Se abrió el editor de otro mensaje ({original[:60]!r}) — no se cambió nada"
                )
            if fragment:
                if match not in original:
                    raise RuntimeError(
                        f"'{match}' no aparece literal en el mensaje — pasá el texto "
                        f"completo nuevo sin --fragment."
                    )
                intended = original.replace(match, new_text, 1)
            else:
                intended = new_text

            for _attempt in range(2):
                _select_all = "Meta+a" if _sys.platform == "darwin" else "Control+a"
                await self._page.keyboard.press(_select_all)
                await self._page.keyboard.press("Delete")
                await self._page.wait_for_timeout(200)
                # No mention popup here: _type_mention drives the compose
                # box, and pulled the focus out of this editor (RuGIAR
                # 2026-10-30: 'el editor muestra ""'). "@Name" stays text.
                expected = await self._type_compose(intended, mentions=False)
                shown = await self._page.evaluate(_EDIT_DIALOG_TEXT_JS)
                if shown is not None and _same_letters(shown, expected):
                    break
                print(f"[wavi] edit_message: {_cancel_reason(shown)} — reintento", file=_sys.stderr)
            else:
                raise RuntimeError(
                    f"El texto en el editor no coincide ({_cancel_reason(shown)}) — "
                    "se canceló la edición, el mensaje quedó como estaba."
                )
        except Exception:
            await self._page.keyboard.press("Escape")
            await self._page.wait_for_timeout(400)
            raise

        if not await self._page.evaluate(_CLICK_SEND_EDIT_JS):
            await self._page.keyboard.press("Enter")
        await self._page.wait_for_timeout(1500)
        if await self._page.evaluate(_EDIT_DIALOG_FOCUS_JS):
            await self._page.keyboard.press("Escape")
            raise RuntimeError("El diálogo de edición no se cerró — la edición no se guardó")

        own_after = [m for m in await self._page.evaluate(_CHAT_MESSAGES_JS) or [] if m.get("own")]
        saved = next((m["text"] for m in reversed(own_after)
                      if _same_letters(m.get("text") or "", expected)), None)
        return {
            "id": target["id"],
            "sent_at": sent_at.isoformat(timespec="minutes") if sent_at else None,
            "before": original,
            "after": saved,
            "verified": saved is not None,
        }

    async def reply_message(
        self, match: str, text: str, *, sender: str | None = None, index: int | None = None,
    ) -> dict:
        """Reply to (quote) one message of the open chat — own or someone else's.

        MATCH/SENDER/INDEX pick the message (see _locate_message). Nothing is
        sent unless WA's quote panel above the compose box shows that
        message; any failure cancels the quote with Escape. TEXT then goes
        through send_message() with all of its guards.
        """
        target, opened = await self._pick_and_open_menu(
            match, ("Responder", "Reply"), sender=sender, index=index)
        if not opened:
            raise RuntimeError("WhatsApp no ofrece 'Responder' para ese mensaje — no se envió nada")
        await self._page.wait_for_timeout(800)

        try:
            preview = await self._page.evaluate(_REPLY_PREVIEW_JS)
            if not _roughly_contains(preview, target["text"]):
                raise RuntimeError(
                    f"La cita no muestra el mensaje elegido (muestra {(preview or '')[:60]!r}) "
                    "— no se envió nada"
                )
            await self.send_message(text)
        except Exception:
            # Leave no dangling quote: the next send would carry it.
            await self._page.keyboard.press("Escape")
            await self._page.wait_for_timeout(300)
            raise
        await self._page.wait_for_timeout(800)

        own = [m for m in await self._page.evaluate(_CHAT_MESSAGES_JS) or [] if m.get("own")]
        last = own[-1] if own else {}
        verified = bool(last) and _same_letters(last.get("text") or "", text) \
            and _roughly_contains(last.get("quoted"), target["text"])
        return {
            "quoted_id": target["id"],
            "quoted_sender": _row_sender(target) or None,
            "quoted_text": target["text"],
            "sent": text,
            "verified": verified,
        }

    PICKER_SCROLLS = 60

    async def react_message(
        self, emoji: str, *, match: str | None = None, sender: str | None = None,
        index: int | None = None, remove: bool = False,
    ) -> dict:
        """React with EMOJI to one message of the open chat (own or not).

        MATCH/SENDER/INDEX pick it like reply_message; without MATCH it is
        the LAST message on screen (from SENDER, if given). EMOJI is the
        emoji itself (👍) — one of WA's six quick ones is a click, any other
        is looked up in the full picker — or a word to search there
        ("fuego" → its first result). Already reacted with it → nothing is
        clicked (a second click would remove it). REMOVE takes my reaction
        off instead. Verified by reopening the menu: my emoji must show
        pressed (or none, with REMOVE).
        """
        target = await self._pick_reaction_target(match, sender=sender, index=index)
        x, y = await self._target_point(target)
        row = await self._page.evaluate(_MSG_AT_POINT_JS, [x, y])
        if not row:
            raise RuntimeError("No encontré el mensaje elegido en pantalla — no se reaccionó")
        # Guard against the chat moving between screenshot and click — only
        # on real text (OCR of a voice note or photo is noise, not a check).
        want = (target.get("text") or "").strip()
        if sum(ch.isalpha() for ch in want) >= 6 and not _roughly_contains(row["text"], want[:80], 0.6):
            raise RuntimeError(
                f"El mensaje bajo el cursor no es el elegido ({row['text'][:60]!r}) — "
                "el chat se movió; no se reaccionó")

        shown_before = await self._page.evaluate(_MSG_REACTIONS_JS, row["id"])
        bar = await self._open_reaction_bar(x, y)
        # My reaction, when it is one of the six quick ones, shows pressed in
        # the bar. Any other emoji of mine only shows in the message's
        # reaction label, mixed with everyone else's.
        mine = next((q for q in bar["quick"] if q["pressed"]), None)
        word = _is_reaction_word(emoji)
        try:
            if remove:
                if mine is None:
                    await self._close_menu()
                    if shown_before:
                        raise RuntimeError(
                            f"El mensaje tiene reacciones ({shown_before}) pero ninguna tuya entre "
                            "👍 ❤️ 😂 😮 😢 🙏 — wavi solo sabe quitar esas; no se tocó nada.")
                    return self._reaction_result(target, row, None, "unchanged", shown_before)
                await self._page.mouse.click(mine["x"], mine["y"])
                chosen, action = mine["emoji"], "removed"
            elif not word and mine and _same_emoji(mine["emoji"], emoji):
                await self._close_menu()
                return self._reaction_result(target, row, mine["emoji"], "unchanged", shown_before)
            else:
                quick = None if word else next(
                    (q for q in bar["quick"] if _same_emoji(q["emoji"], emoji)), None)
                if quick:
                    await self._page.mouse.click(quick["x"], quick["y"])
                    chosen = quick["emoji"]
                else:
                    chosen = await self._pick_from_reaction_picker(bar, emoji, word, shown_before)
                    if chosen is None:   # already on the message — maybe mine: don't toggle it off
                        found = emoji if not word else "ese emoji"
                        await self._close_menu()
                        res = self._reaction_result(target, row, None, "unchanged", shown_before)
                        res["note"] = (f"el mensaje ya tiene {found} ({shown_before}); no lo toqué "
                                       "porque si es tuyo otro click lo quitaría")
                        return res
                action = "reacted"
        except Exception:
            await self._close_menu()
            raise
        await self._page.wait_for_timeout(1_500)

        # Verify: reopen the same message's menu and read what's pressed,
        # plus the message's own reaction label. WA can take a moment to
        # reflect the change (live 2026-11-25: 👍 applied, first look missed
        # it), so look twice before calling it unconfirmed.
        verified, shown = False, None
        for attempt in range(2):
            if attempt:
                await self._page.wait_for_timeout(1_500)
            shown = await self._page.evaluate(_MSG_REACTIONS_JS, row["id"])
            here = await self._page.evaluate(_MSG_TEXT_POINT_JS, row["id"]) or {"x": x, "y": y}
            try:
                check = await self._open_reaction_bar(here["x"], here["y"])
            except RuntimeError:
                # The click already happened: never report "no se reaccionó"
                # (live 2026-11-25: 🔥 was on, wavi said it wasn't).
                continue
            now = next((q["emoji"] for q in check["quick"] if q["pressed"]), None)
            await self._close_menu()
            if action == "removed":
                verified = now is None
            elif any(_same_emoji(q["emoji"], chosen) for q in check["quick"]):
                verified = now is not None and _same_emoji(now, chosen)
            else:
                verified = now is None and _strip_vs(chosen) in _strip_vs(shown or "")
            if verified:
                break
        result = self._reaction_result(target, row, chosen, action, shown)
        result["verified"] = verified
        return result

    @staticmethod
    def _reaction_result(target: dict, row: dict, emoji: str | None, action: str,
                         shown: str | None) -> dict:
        return {
            "message_id": row["id"],
            "message_sender": _row_sender(target) or None,
            "message_text": _dom_message_text(row["text"]) or (target.get("text") or "")[:200],
            "emoji": emoji,
            "action": action,
            "reactions_shown": shown,
            "verified": action == "unchanged",
        }

    async def _pick_reaction_target(self, match: str | None, **kw) -> dict:
        if match:
            return await self._pick_message(match, **kw)
        from wavi import vision
        sender = kw.get("sender")
        if vision.vision_available():
            import asyncio as _asyncio
            import tempfile as _tempfile
            work = Path(_tempfile.mkdtemp(prefix="wavi_msgs_"))
            shot = await self.screenshot_to_file(work / "chat.png")
            rows = await _asyncio.to_thread(vision.read_message_bubbles, shot, work)
            rows = [{**r, "id": r["key"]} for r in rows]
        else:
            rows = await self._page.evaluate(_CHAT_MESSAGES_JS) or []
        if sender:
            sq = _normalize_name(sender)
            rows = [r for r in rows if sq in _normalize_name(_row_sender(r))]
        if not rows:
            of = f" de '{sender}'" if sender else ""
            raise MessageNotFound(f"No hay mensajes{of} a la vista en el chat")
        return rows[-1]

    async def _target_point(self, target: dict) -> tuple[int, int]:
        if "click_x" in target:
            return target["click_x"], target["click_y"]
        pos = await self._page.evaluate(_MSG_BUBBLE_POS_JS, target["id"])
        if not pos:
            raise RuntimeError("El mensaje dejó de estar en pantalla")
        await self._page.wait_for_timeout(500)
        return pos["x"], pos["y"]

    async def _open_reaction_bar(self, x: int, y: int) -> dict:
        # A right-click now and then opens nothing (live 2026-11-25): try
        # again a few pixels off before giving up.
        for dx in (0, 12, -12):
            await self._page.mouse.move(x + dx, y)
            await self._page.wait_for_timeout(400)
            await self._page.mouse.click(x + dx, y, button="right")
            for _ in range(8):
                await self._page.wait_for_timeout(250)
                bar = await self._page.evaluate(_REACTION_BAR_JS)
                if bar and bar["quick"]:
                    return bar
            await self._close_menu()
        shot = await self._debug_screenshot("reaction_bar_missing")
        raise RuntimeError("WhatsApp no mostró la barra de reacciones para ese mensaje — "
                           f"no se reaccionó. Ver captura: {shot}")

    async def _close_menu(self) -> None:
        """Close an open message menu / reaction picker with ONE Escape (a
        second one would close the chat)."""
        for _ in range(2):
            if not (await self._page.evaluate(_REACTION_BAR_JS)
                    or await self._page.evaluate(_PICKER_SEARCH_JS)):
                return
            await self._page.keyboard.press("Escape")
            await self._page.wait_for_timeout(500)

    async def _pick_from_reaction_picker(self, bar: dict, emoji: str, word: bool,
                                         shown_before: str | None) -> str | None:
        """Pick EMOJI (or WORD's first search result) in the full picker and
        return the emoji clicked — or None, clicking nothing, when that
        emoji is already on the message (SHOWN_BEFORE)."""
        if not bar.get("more"):
            raise RuntimeError("No encontré el '+' para más reacciones")
        await self._page.mouse.click(bar["more"]["x"], bar["more"]["y"])
        search = await self._wait_for(_PICKER_SEARCH_JS, 5_000, step_ms=250)
        if not search:
            raise RuntimeError("No se abrió el selector de reacciones")
        await self._page.wait_for_timeout(500)
        if word:
            await self._page.mouse.click(search["x"], search["y"])
            await self._page.keyboard.type(emoji, delay=50)
            await self._page.wait_for_timeout(1_000)
            hit = await self._page.evaluate(_PICKER_FIND_JS, [emoji, True])
            if not hit:
                raise RuntimeError(f"El buscador de reacciones no encontró nada para '{emoji}' — no se reaccionó")
        else:
            hit = None
            for _ in range(self.PICKER_SCROLLS):
                found = await self._page.evaluate(_PICKER_FIND_JS, [emoji, False])
                if found and "x" in found:
                    hit = found
                    break
                if not found or found.get("end"):
                    break
                await self._page.wait_for_timeout(150)
            if not hit:
                raise RuntimeError(
                    f"No encontré {emoji} en el selector de reacciones — probá con una palabra "
                    f"para buscarlo (ej. 'fuego') — no se reaccionó")
        chosen = hit.get("emoji") or emoji
        if shown_before and _strip_vs(chosen) in _strip_vs(shown_before):
            return None
        # scrollIntoView just moved the grid: let it settle, read the point
        # again, hover, then click (a click right after the scroll was lost
        # live 2026-11-25 — 🎉 never got applied).
        await self._page.wait_for_timeout(400)
        again = await self._page.evaluate(_PICKER_FIND_JS, [chosen, False])
        if again and "x" in again:
            hit = again
        await self._page.mouse.move(hit["x"], hit["y"])
        await self._page.wait_for_timeout(300)
        await self._page.mouse.click(hit["x"], hit["y"])
        return chosen

    async def read_draft(self) -> str:
        """Text sitting in the open chat's compose box ('' when empty)."""
        text = await self._page.evaluate(_COMPOSE_TEXT_JS)
        if text is None:  # unknown editor DOM — fall back to the raw box text
            text = await self._page.evaluate(_COMPOSE_RAW_TEXT_JS)
        return (text or "").strip()

    async def clear_draft(self) -> str:
        """Empty the open chat's compose box and return what it held.

        Only keystrokes inside the focused box (select-all + Delete) — no
        reload, no storage. Raises RuntimeError if the box doesn't end empty.
        """
        import sys as _sys
        draft = await self.read_draft()
        if not draft:
            return ""
        info = await self._page.evaluate(_FIND_COMPOSE_INPUT_JS)
        if not info.get("found"):
            raise RuntimeError("No se encontró la caja de mensaje del chat")
        _select_all = "Meta+a" if _sys.platform == "darwin" else "Control+a"
        for _attempt in range(2):
            await self._page.mouse.click(info["x"], info["y"])
            await self._page.wait_for_timeout(300)
            if not await self._page.evaluate(_FOCUS_IN_COMPOSE_JS):
                continue
            await self._page.keyboard.press(_select_all)
            await self._page.keyboard.press("Delete")
            await self._page.wait_for_timeout(400)
            if await self._page.evaluate(_CHECK_COMPOSE_EMPTY_JS):
                return draft
        raise RuntimeError("No pude vaciar la caja de mensaje — el borrador sigue ahí")

    async def send_message(self, text: str, *, discard_draft: bool = False,
                           mentions: bool = True) -> dict:
        """Type and send a message in the currently open chat.

        Handles multi-line text (\\n → Shift+Enter so WA doesn't send early).
        After pressing Enter, verifies compose box emptied; falls back to the
        send button if Enter was configured as new-line in this WA session.
        MENTIONS: "@Name" becomes a real mention of a group participant
        (see _type_mention); off, "@" is typed as plain text.

        Returns metadata: {selector, x, y} of the input box used.
        Raises RuntimeError if no compose input is found or send fails.
        """
        info, discarded = await self._focus_empty_compose(discard_draft)
        await self._type_verified(text, mentions=mentions, read_js=_COMPOSE_TEXT_JS)

        await self._page.keyboard.press("Enter")
        await self._page.wait_for_timeout(1000)

        # Verify the compose box is now empty (message was sent, not just new-lined).
        sent = await self._page.evaluate(_CHECK_COMPOSE_EMPTY_JS)
        if not sent:
            # WA may be configured to use Enter as new-line — click the send button.
            clicked = await self._page.evaluate(_CLICK_SEND_BTN_JS)
            await self._page.wait_for_timeout(800)
            if not clicked:
                raise RuntimeError("No se pudo enviar el mensaje: Enter no envió y no se encontró botón Send")
            still_there = not await self._page.evaluate(_CHECK_COMPOSE_EMPTY_JS)
            if still_there:
                raise RuntimeError("Mensaje sigue en el compose box después de intentar Send — no fue enviado")

        return {"selector": info.get("selector"), "x": info["x"], "y": info["y"],
                "discarded_draft": discarded}

    PREVIEW_TIMEOUT_MS = 30_000

    async def send_files(self, paths: list[Path], caption: str = "", *,
                         discard_draft: bool = False, mentions: bool = True) -> dict:
        """Send PATHS as attachments in the currently open chat, CAPTION on
        the first one. Same guards as send_message: no glued draft, focus
        before typing, caption verified before Enter. Waits until WA has
        finished uploading (the clock tick is gone), so a lazy Chrome isn't
        stopped mid-upload. Any failure with the preview open discards it —
        nothing is left half-done.

        Returns metadata: {files, discarded_draft}.
        """
        _info, discarded = await self._focus_empty_compose(discard_draft)
        await self._page.evaluate(_ADD_ATTACH_INPUT_JS, _ATTACH_INPUT_ID)
        await self._set_input_files_by_path(f"#{_ATTACH_INPUT_ID}", paths)
        if await self._page.evaluate(_PASTE_FILES_JS, _ATTACH_INPUT_ID) != len(paths):
            raise RuntimeError("No se pudieron pegar los archivos en el chat — no se envió nada")

        box = await self._wait_for(_CAPTION_BOX_JS, self.PREVIEW_TIMEOUT_MS)
        if not box:
            raise RuntimeError("WhatsApp no abrió la vista previa de los adjuntos — no se envió nada")
        try:
            await self._page.mouse.click(box["x"], box["y"])
            await self._page.wait_for_timeout(300)
            if not await self._page.evaluate(_FOCUS_IN_CAPTION_JS):
                raise RuntimeError("La caja del texto del adjunto no tomó el foco — no se envió nada")
            if caption:
                await self._type_verified(caption, mentions=mentions, read_js=_CAPTION_TEXT_JS)
            await self._page.keyboard.press("Enter")
            if not await self._wait_for(f"() => !({_CAPTION_BOX_JS})()", 5_000):
                raise RuntimeError("La vista previa sigue abierta después de Enter — no se envió nada")
        except Exception:
            await self._discard_preview()
            raise

        # Uploads run in the background after the preview closes; the clock
        # tick may take a moment to show up, so give it a chance first.
        size_mb = sum(p.stat().st_size for p in paths) / 1e6
        await self._survive_disconnects(lambda: self._wait_for(_PENDING_SEND_JS, 3_000))
        if not await self._survive_disconnects(lambda: self._wait_for(
                f"() => !({_PENDING_SEND_JS})()", int(120_000 + 10_000 * size_mb))):
            raise RuntimeError("El adjunto sigue subiendo (reloj en el mensaje) — revisá el chat")
        return {"files": len(paths), "discarded_draft": discarded}

    MAX_RECONNECTS = 5

    async def _survive_disconnects(self, step):
        """Run STEP, reconnecting and running it again when Playwright loses
        Chrome. A big upload makes Chrome report the request body over CDP,
        a message larger than Playwright accepts, so Playwright drops the
        connection while Chrome and WA carry on (seen live 2026-10-26: 62
        and 97 MB files, ~40 s after Enter). The message is already out by
        then — failing would invite a duplicate resend."""
        from playwright.async_api import Error as PlaywrightError
        for attempt in range(self.MAX_RECONNECTS + 1):
            try:
                return await step()
            except PlaywrightError as e:
                if "closed" not in str(e) or attempt == self.MAX_RECONNECTS:
                    raise
            import sys as _sys
            print("[wavi] Se perdió la conexión con Chrome durante la subida — reconectando",
                  file=_sys.stderr)
            with contextlib.suppress(Exception):
                await self.close()
            await self.connect()

    async def _set_input_files_by_path(self, selector: str, paths: list[Path]) -> None:
        """Point the file input at PATHS on disk. Chrome runs on this same
        machine, so CDP hands it the paths and it reads the files itself.
        Playwright's set_input_files over connect_over_cdp ships the bytes
        instead and refuses more than 50 MB per call (RuGIAR 2026-10-26: a
        97 MB deck couldn't go out)."""
        cdp = await self._page.context.new_cdp_session(self._page)
        try:
            root = (await cdp.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
            node = await cdp.send("DOM.querySelector", {"nodeId": root, "selector": selector})
            await cdp.send("DOM.setFileInputFiles", {
                "nodeId": node["nodeId"], "files": [str(p.resolve()) for p in paths]})
        finally:
            await cdp.detach()

    async def _wait_for(self, js: str, timeout_ms: int, step_ms: int = 500):
        """Poll JS until it returns something truthy (returned) or TIMEOUT_MS
        passes (None)."""
        for _ in range(max(1, timeout_ms // step_ms)):
            result = await self._page.evaluate(js)
            if result:
                return result
            await self._page.wait_for_timeout(step_ms)
        return None

    async def _discard_preview(self) -> None:
        """Close WA's attachment preview without sending (Escape → Descartar)."""
        await self._page.keyboard.press("Escape")
        await self._page.wait_for_timeout(500)
        await self._page.evaluate(_CONFIRM_DISCARD_JS)
        await self._page.wait_for_timeout(500)

    async def _focus_empty_compose(self, discard_draft: bool) -> tuple[dict, str]:
        """Find the open chat's compose box, make sure it holds no draft
        (discarding it only with DISCARD_DRAFT) and give it focus.
        Returns (box info, discarded draft text)."""
        info = await self._page.evaluate(_FIND_COMPOSE_INPUT_JS)
        if not info.get("found"):
            raise RuntimeError("No se encontró el input de mensajes (compose box) en el chat actual")

        # A draft already in the box would be sent glued to TEXT — and it may
        # be a leftover from a misdirected search (DataLake 2026-10-03).
        discarded = ""
        if not await self._page.evaluate(_CHECK_COMPOSE_EMPTY_JS):
            if not discard_draft:
                draft = await self.read_draft()
                raise RuntimeError(
                    f"El chat tiene un borrador en la caja de mensaje ({draft[:80]!r}) — no "
                    "se envía nada para no mezclarlo con el mensaje. Miralo con 'wavi draft "
                    "show', vacialo con 'wavi draft clear' o reenviá con --discard-draft."
                )
            import sys as _sys
            discarded = await self.clear_draft()
            print(f"[wavi] borrador descartado: {discarded!r}", file=_sys.stderr)

        # Never type before the compose box actually holds focus: keystrokes
        # sent while WA is still settling are lost — real case 2026-10-08,
        # "Matías, ya vi..." arrived as "atías, ya vi..." (DataLake).
        for _attempt in range(3):
            await self._page.mouse.click(info["x"], info["y"])
            await self._page.wait_for_timeout(300)
            if await self._page.evaluate(_FOCUS_IN_COMPOSE_JS):
                break
        else:
            raise RuntimeError("La caja de mensaje no tomó el foco — no se envió nada")
        return info, discarded

    async def _type_verified(self, text: str, *, mentions: bool, read_js: str) -> None:
        """Type TEXT into the focused editor and check READ_JS shows exactly
        that before anything is sent. One clean retry; else RuntimeError."""
        # Type, then check the box holds exactly TEXT before pressing Enter.
        # One clean retry; if it still differs, nothing is sent.
        for _attempt in range(2):
            expected = await self._type_compose(text, mentions=mentions)
            typed = await self._page.evaluate(read_js)
            if typed is None or _same_letters(typed, expected):
                break
            import sys
            print(
                f"[wavi] send_message: compose shows {typed[:60]!r}, expected "
                f"{expected[:60]!r} — clearing", file=sys.stderr,
            )
            _select_all = "Meta+a" if sys.platform == "darwin" else "Control+a"
            await self._page.keyboard.press(_select_all)
            await self._page.keyboard.press("Delete")
            await self._page.wait_for_timeout(300)
        else:
            raise RuntimeError(
                "El texto en la caja de mensaje no coincide con el mensaje "
                "(se perdieron o cambiaron caracteres) — no se envió nada"
            )

    async def _type_compose(self, text: str, *, mentions: bool = True) -> str:
        """Type TEXT into the focused compose box. Newlines become Shift+Enter
        so WA doesn't send each line as a separate message.

        With MENTIONS, "@Name" at a word start becomes a real mention when
        Name is a participant of the open group (see _type_mention); the
        rest stays plain text. Returns the text the box is expected to show
        afterwards — a mention renders as the participant's full name, so the
        caller must verify against this, not against TEXT.
        """
        # Playwright types "\r" as a bare Enter, which sends the message cut
        # at its first line: CRLF / CR text (Windows) becomes plain "\n".
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        expected: list[str] = []
        for i, full in enumerate(lines):
            line = full
            if i > 0:
                line = await self._absorb_list_autoprefix(line)
            shown = full[:len(full) - len(line)]          # marker WA inserted itself
            if line:
                shown += await self._type_line(line, mentions=mentions)
            expected.append(shown)
            if i < len(lines) - 1:
                await self._page.keyboard.press("Shift+Enter")
                await self._page.wait_for_timeout(150)
        await self._page.wait_for_timeout(500)
        return "\n".join(expected)

    async def _type_line(self, line: str, *, mentions: bool = True) -> str:
        """Type one line; each "@Name" goes through _type_mention. Returns
        what the box is expected to show for it."""
        if not mentions or "@" not in line:
            await self._page.keyboard.type(line, delay=30)
            return line
        shown = ""
        pos = 0
        for m in _MENTION_RE.finditer(line):
            if m.start() < pos:
                continue
            chunk = line[pos:m.start()]
            if chunk:
                await self._page.keyboard.type(chunk, delay=30)
                shown += chunk
            rendered, pos = await self._type_mention(line, m.start())
            shown += rendered
        tail = line[pos:]
        if tail:
            await self._page.keyboard.type(tail, delay=30)
            shown += tail
        return shown

    async def _type_mention(self, line: str, at: int) -> tuple[str, int]:
        """Type the "@Name" that starts at LINE[AT] as a real mention when it
        names a participant of the open group (DataLake 2026-10-13: typed as
        plain text, WA's popup stayed open and ate characters).

        Types "@" + the first word, reads the popup rows that appeared
        (_MENTION_ROWS_JS, diffed against the box's surroundings before the
        "@"), picks the row the following words name (_pick_mention) and
        clicks it — WA replaces the typed word with the mention chip. No
        popup, no match, or a click that changed nothing: the text stays as
        written (popup closed with Escape so the next Enter sends instead of
        picking a row). Returns (what the box shows for it, offset in LINE
        where plain typing resumes).
        """
        rest = line[at + 1:]
        first = _MENTION_WORD_RE.match(rest)
        # Only the word's core goes to WA's filter ("@Vito," would match nobody);
        # the punctuation is typed back as plain text either way.
        core = first.group().rstrip(_MENTION_TRAIL_PUNCT) if first else ""
        if not core:
            await self._page.keyboard.type("@", delay=30)
            return "@", at + 1
        plain = "@" + core
        plain_end = at + 1 + len(core)

        before_rows = await self._page.evaluate(_MENTION_ROWS_JS) or []
        before_text = await self._page.evaluate(_COMPOSE_TEXT_JS)
        await self._page.keyboard.type(plain, delay=30)
        await self._page.wait_for_timeout(600)
        seen = {(r.get("text"), r.get("y")) for r in before_rows}
        rows = [r for r in (await self._page.evaluate(_MENTION_ROWS_JS) or [])
                if (r.get("text"), r.get("y")) not in seen]
        if not rows:
            return plain, plain_end          # not a group / popup not detected

        pick = _pick_mention(rows, rest)
        if pick is None:
            await self._page.keyboard.press("Escape")   # leave "@word" as text
            await self._page.wait_for_timeout(200)
            return plain, plain_end
        row, end = pick

        await self._page.mouse.click(row["x"], row["y"])
        await self._page.wait_for_timeout(500)
        after_text = await self._page.evaluate(_COMPOSE_TEXT_JS)
        rendered = None
        if isinstance(before_text, str) and isinstance(after_text, str) \
                and after_text.startswith(before_text):
            rendered = after_text[len(before_text):]
        if rendered is None:
            rendered = "@" + row["name"] + " "     # unknown editor DOM — best guess
        elif _same_letters(rendered, plain):
            # The click inserted nothing: keep what was typed, type the rest.
            if await self._page.evaluate(_MENTION_ROWS_JS):
                await self._page.keyboard.press("Escape")
                await self._page.wait_for_timeout(200)
            return plain, plain_end
        if not await self._page.evaluate(_FOCUS_IN_COMPOSE_JS):
            info = await self._page.evaluate(_FIND_COMPOSE_INPUT_JS)
            if info.get("found"):
                await self._page.mouse.click(info["x"], info["y"])
                await self._page.keyboard.press("End")
                await self._page.wait_for_timeout(200)
        pos = at + 1 + end
        if rendered.endswith(" ") and line[pos:pos + 1] == " ":
            pos += 1                         # WA already put the space after the chip
        return rendered, pos

    async def _absorb_list_autoprefix(self, line: str) -> str:
        """Reconcile LINE with whatever WA auto-inserted on the new line.

        Inside a list WA continues it on its own ("2. ", "• "). If LINE
        already starts with that marker, only the rest is typed; otherwise
        the marker is erased so LINE comes out exactly as written.
        """
        auto = await self._page.evaluate(_LAST_COMPOSE_LINE_JS)
        marker = (auto or "").strip()
        if not marker:
            return line
        if line.startswith(marker):
            return line[len(marker):].lstrip(" ")
        for _ in range(len(auto)):
            await self._page.keyboard.press("Backspace")
        return line

    async def _click_new_chat_via_vision(self) -> bool:
        """Locates the "new chat" button via vision
        (wavi/vision_grounding.py::locate_new_chat_button — the WA-green
        filled circular button, detected by icon presence + fill color, not
        by which SVG WA happens to draw inside it) and clicks its center
        with Playwright. This is the intended permanent path — see
        _OPEN_NEW_CHAT_JS's comment above: a DOM lookup is only ever this
        migration's temporary bridge, never treated as done.

        Returns False (never raises) if the vision-omniparser extra/weights
        aren't installed, or the button isn't found in the current
        screenshot — callers fall back to the DOM path in that case.
        """
        try:
            from wavi.vision_grounding import locate_new_chat_button
        except ImportError:
            return False

        import tempfile

        # Broad catch is deliberate: any failure to screenshot/locate means
        # "vision couldn't do this right now" (a mocked/fake page in tests,
        # a mid-navigation screenshot glitch live, an unreadable temp file)
        # — same "not an error, just unavailable" contract as the rest of
        # vision_grounding.py. Only the click below, once we HAVE a box,
        # is allowed to raise for real.
        try:
            with tempfile.TemporaryDirectory() as tmp:
                shot_path = Path(tmp) / "header.png"
                await self._page.screenshot(path=str(shot_path))
                box = locate_new_chat_button(shot_path)
        except Exception:
            return False

        if box is None:
            return False

        await self._page.mouse.click(box["x"] + box["w"] / 2, box["y"] + box["h"] / 2)
        return True

    async def navigate_to_new_chat(self) -> None:
        """Open the WhatsApp 'New chat' panel and wait for the contact list to appear.

        Real bug, 2026-08-26: _resolve_contact's refresh-on-no-match path
        calls this right after search_contacts() leaves text typed in the
        sidebar search box (never cleared) — with search active, WA hides
        the pencil/new-chat button, so it couldn't be found (true for vision
        too: the button just isn't rendered). Ensuring a clean sidebar state
        first fixes it for every caller, not just that one.
        """
        await self.ensure_chat_list()
        clicked = await self._click_new_chat_via_vision()
        if not clicked:
            clicked = await self._page.evaluate(_OPEN_NEW_CHAT_JS)
        if not clicked:
            raise RuntimeError("Could not find the 'new chat' button in WA Web (vision + DOM both failed)")
        # Wait for the contact list items to render
        await self._page.wait_for_selector('[role="listitem"]', timeout=8_000)
        await self._page.wait_for_timeout(500)

    async def add_contact(self, phone: str, first_name: str, last_name: str = "", *,
                          sync_to_phone: bool = False) -> dict:
        """Save PHONE as a new contact named FIRST_NAME [LAST_NAME] through
        WA Web's own form (New chat → Nuevo contacto).

        The country is chosen from PHONE's international prefix (country
        codes are prefix-free, so the first 1-3 digit prefix that matches a
        country exactly is it); the rest goes in the phone field. Nothing is
        saved unless WA itself says the number is on WhatsApp. SYNC_TO_PHONE
        turns on "Sincronizar contacto con el teléfono" (off by default:
        the contact then lives in WhatsApp only). Raises RuntimeError — after
        backing out of the form — when anything doesn't check out.
        """
        import sys as _sys
        digits = _phone_digits(phone)
        if digits is None:
            raise RuntimeError(f"'{phone}' no es un número de teléfono")
        if not first_name.strip():
            raise RuntimeError("Falta el nombre del contacto")

        await self.navigate_to_new_chat()
        btn = await self._page.evaluate(_BTN_BY_TEXT_JS, "Nuevo contacto")
        if not btn:
            await self.close_new_chat()
            raise RuntimeError("No encontré 'Nuevo contacto' en el panel de nuevo chat")
        await self._page.mouse.click(btn["x"], btn["y"])
        if not await self._wait_for(f"() => ({_CONTACT_FORM_FIELD_JS})('Nombre')", 8_000):
            raise RuntimeError("No se abrió el formulario 'Nuevo contacto'")
        await self._page.wait_for_timeout(1_200)  # let the slide-in animation finish

        try:
            await self._fill_contact_field("Nombre", first_name.strip())
            if last_name.strip():
                await self._fill_contact_field("Apellido", last_name.strip())
            national = await self._select_contact_country(digits)
            await self._fill_contact_field("Número de teléfono", national, clear=True, paste=True)

            # WA re-checks the number as it changes, so a verdict on a
            # half-typed number can still be on screen (live 2026-11-24: "no
            # está en WhatsApp" flashed for RENAPER's valid number). Only a
            # verdict that holds for 4 polls in a row counts.
            state, same = None, 0
            for _ in range(40):
                await self._page.wait_for_timeout(500)
                now = await self._page.evaluate(_CONTACT_PHONE_STATE_JS)
                same = same + 1 if (now and now == state) else 0
                state = now
                if same >= 3:
                    break
            if state != "ok":
                why = {"not_on_wa": "ese número no está en WhatsApp",
                       "invalid": "WA dice que el número no es válido para el país"}.get(
                           state, "WA no confirmó el número")
                raise RuntimeError(f"No se guardó el contacto: {why} (+{digits}).")

            if sync_to_phone:
                sw = await self._page.evaluate(_CONTACT_FORM_FIELD_JS,
                                               "Sincronizar contacto con el teléfono")
                if sw and not sw["checked"]:
                    await self._page.mouse.click(sw["x"], sw["y"])
                    await self._page.wait_for_timeout(500)

            save = await self._page.evaluate(_BTN_BY_TEXT_JS, "Guardar contacto")
            if not save:
                raise RuntimeError("No apareció el botón 'Guardar contacto'")
            await self._page.mouse.click(save["x"], save["y"])
            gone = await self._wait_for(
                f"() => !({_CONTACT_FORM_FIELD_JS})('Nombre')", 15_000)
            if not gone:
                raise RuntimeError("Hice click en 'Guardar contacto' pero el formulario sigue abierto")
        except Exception:
            shot = await self._debug_screenshot("add_contact_failed")
            print(f"[wavi] add_contact: captura {shot}", file=_sys.stderr)
            await self._leave_contact_form()
            raise

        await self._page.wait_for_timeout(1_000)
        await self.ensure_chat_list()
        name = f"{first_name.strip()} {last_name.strip()}".strip()
        return {"name": name, "phone": f"+{digits}", "synced": sync_to_phone}

    async def _fill_contact_field(self, label: str, text: str, *, clear: bool = False,
                                  paste: bool = False) -> None:
        # The form slides in: coordinates read too early miss the field, so
        # re-read and retry until the click actually focuses it.
        for _ in range(4):
            field = await self._page.evaluate(_CONTACT_FORM_FIELD_JS, label)
            if not field:
                raise RuntimeError(f"No encontré el campo '{label}' del formulario")
            await self._page.mouse.click(field["x"], field["y"])
            await self._page.wait_for_timeout(400)
            field = await self._page.evaluate(_CONTACT_FORM_FIELD_JS, label)
            if field and field["focused"]:
                break
            await self._page.wait_for_timeout(600)
        else:
            raise RuntimeError(f"El campo '{label}' no tomó el foco — no se escribió nada")
        if clear or field["text"]:
            import sys as _sys
            await self._page.keyboard.press("Meta+a" if _sys.platform == "darwin" else "Control+a")
            await self._page.keyboard.press("Delete")
        if paste:
            await self._page.keyboard.insert_text(text)  # one input event, one validation
        else:
            await self._page.keyboard.type(text, delay=40)
        await self._page.wait_for_timeout(300)

    async def _select_contact_country(self, digits: str) -> str:
        """Pick the country whose code prefixes DIGITS; return the national
        part to type in the phone field."""
        current = await self._page.evaluate(_CONTACT_FORM_COUNTRY_JS)
        if not current:
            raise RuntimeError("No encontré el selector de país del formulario")
        if current["code"] and digits.startswith(current["code"]) and len(digits) > len(current["code"]):
            return digits[len(current["code"]):]
        for n in (1, 2, 3):
            prefix = digits[:n]
            await self._page.mouse.click(current["x"], current["y"])
            await self._page.wait_for_timeout(1_000)
            await self._page.keyboard.type(prefix, delay=60)
            await self._page.wait_for_timeout(800)
            options = await self._page.evaluate(_COUNTRY_OPTIONS_JS)
            hit = next((o for o in options if o["code"] == prefix), None)
            if hit:
                await self._page.mouse.click(hit["x"], hit["y"])
                await self._page.wait_for_timeout(800)
                return digits[n:]
            await self._page.keyboard.press("Escape")
            await self._page.wait_for_timeout(600)
        raise RuntimeError(f"No reconozco el código de país de +{digits}")

    async def _leave_contact_form(self) -> None:
        """Back out of a half-filled "Nuevo contacto" form without saving."""
        try:
            for _ in range(3):
                back = await self._page.evaluate(_BTN_BY_TEXT_JS, "Atrás")
                if not back:
                    break
                await self._page.mouse.click(back["x"], back["y"])
                await self._page.wait_for_timeout(700)
            await self.ensure_chat_list()
        except Exception:
            pass

    async def extract_contacts(self) -> list[dict]:
        """Extract all visible contacts from the new-chat panel.

        Returns a list of dicts with keys 'name' (str) and 'subtitle' (str).
        Must be called after navigate_to_new_chat().
        """
        return await self._page.evaluate(_EXTRACT_CONTACTS_JS)

    async def close_new_chat(self) -> None:
        """Close the new-chat panel by clicking the back button (or pressing Escape)."""
        closed = await self._page.evaluate(_CLOSE_NEW_CHAT_JS)
        if not closed:
            await self._page.keyboard.press("Escape")
        await self._page.wait_for_timeout(400)

    async def get_contacts_scroll_state(self) -> dict | None:
        """Return {scrollTop, scrollHeight, clientHeight} of the contacts list container, or None."""
        return await self._page.evaluate(_CONTACTS_SCROLL_STATE_JS)

    async def scroll_contacts_down(self, css_pixels: int = 500) -> dict | None:
        """Scroll the contacts list down by css_pixels. Returns {before, after} scrollTop values."""
        return await self._page.evaluate(_SCROLL_CONTACTS_DOWN_JS, css_pixels)

    async def extract_visible_contacts(self) -> list[dict]:
        """Extract contacts currently visible in the viewport with their y-position.

        Returns list of {name, subtitle, vy} — only items within the viewport bounds.
        Must be called after navigate_to_new_chat().
        """
        return await self._page.evaluate(_EXTRACT_VISIBLE_CONTACTS_JS)

    async def extract_sidebar_updates(self) -> list[dict]:
        """Snapshot every visible chat row in the main sidebar via DOM.

        Returns list of {name, last_message, timestamp, direction} per chat.
        direction is "outbound" when a delivery-tick icon is present in the
        preview row, "inbound" otherwise.
        """
        return await self._page.evaluate(_EXTRACT_SIDEBAR_UPDATES_JS)

    async def ensure_chat_list(self) -> None:
        """Navigate browser to the clean main chat list.

        Handles leftover states from previous commands:
        - "Nuevo chat" panel open → JS back-button click (_CLOSE_NEW_CHAT_JS)
        - Sidebar search bar filled → JS back-button / input clear (_CLEAR_SIDEBAR_SEARCH_JS)
        - Any other overlay → Escape as final safety net
        """
        await self._page.evaluate(_CLOSE_NEW_CHAT_JS)
        await self._page.wait_for_timeout(300)
        await self._page.evaluate(_CLEAR_SIDEBAR_SEARCH_JS)
        await self._page.wait_for_timeout(300)
        # Single Escape as safety net for any remaining overlay (e.g. a dialog).
        await self._page.keyboard.press("Escape")
        await self._page.wait_for_timeout(250)
        try:
            await self._page.wait_for_selector(
                '[data-testid="chat-list"], #pane-side', timeout=3_000
            )
        except Exception:
            pass


# ── Module-level helpers ──────────────────────────────────────────────────────

def _port_listening(port: int) -> bool:
    import socket
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _kill_port(port: int) -> None:
    """Kill any process listening on port (cleanup zombie Chromes)."""
    result = subprocess.run(
        ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
        capture_output=True, text=True,
    )
    for pid in result.stdout.strip().split("\n"):
        if pid.strip():
            subprocess.run(["kill", "-9", pid.strip()], capture_output=True)
