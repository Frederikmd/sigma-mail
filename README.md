# Σ Mail - interactive feedback prototype

The original three-pane mailbox is extended with a separate composer, temporary
drafts, Reply/Forward prefills, predefined templates, literal search and simulated
connectivity. It now also supports syntax-validated simulated submission and
simulated Move, Delete-to-Trash, new folders and explicit read/unread actions.
It uses fictional in-memory data; all changes reset when the app
closes. The architecture's UI, offline, sending and template sections guided this
increment. Its broader design does not authorise further implementation.

## Windows PowerShell setup and launch

Python 3.11 must already be installed. From a new checkout:

```powershell
Set-Location -LiteralPath 'D:\School\software teknologi\SigmaMailClient'
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m sigma_mail
```

The local environment already exists in this workspace. Launch it with:

```powershell
Set-Location -LiteralPath 'D:\School\software teknologi\SigmaMailClient'
.\.venv\Scripts\python.exe -m sigma_mail
```

No environment activation or execution-policy change is needed. Runtime packages
remain in `requirements.txt`; Black is in `requirements-dev.txt` only. No new
runtime dependency was needed for this increment.

## What you can try

The mock scenario represents Lukas as the client and Daniel Frost, Frederik Dybdal,
Bertram Obel and Torsten Jacobi as the developers. Frederik is the demo mailbox
owner. Client review messages and replies go to Lukas; development notes and
checklists stay within the developer team. All `example.org` addresses are demo
placeholders, and the messages are fictional.

- Select folders/messages; resize the panes and scroll. Bodies are plain text.
  Inbox and Project share one message identity. Trash starts empty. The room-reservation
  message has headers but no body. Opening a message never changes read status.
- Use **Write email** (`Ctrl+N`). Edit To, CC, BCC, subject and body; **Save draft**
  (`Ctrl+S`) stores a temporary snapshot. Find it in Drafts and use **Open draft**
  or double-click it. Reopening an already open draft brings its composer forward.
  Incomplete recipient input and empty subject/body are allowed for drafts.
- Reply uses Reply-To, otherwise From, and adds a reply subject, quotation and
  references. Forward adds labelled headers/body and leaves destinations empty.
  Neither copies original BCC recipients. Both require a complete available body.
- A modified composer offers Save / Discard / Cancel when closed, including when
  closing the main window. Discard preserves a previously saved version, if any.
  **Saved drafts still disappear when the application closes.**
- **Send (simulated)** validates every supplied To/CC/BCC address and the subject,
  then creates one in-memory Sent snapshot. At least one recipient is required;
  empty subject/body are valid. Errors appear near the affected field and focus it,
  preserving all input. Invalid input can still be saved as a draft. Successful
  submission removes the unsent draft and freezes the composer snapshot against
  repeated clicks, saving or further edits. The notice says **“Simulated submission
  - nothing was sent.”** This is not real submission or confirmed delivery.
- Choose a predefined template and apply it. Existing subject/body require an
  explicit Replace / Cancel choice. Recipients stay unchanged; editing the copy
  does not change the template. Template management is unavailable.
- **Search mail** is case-insensitive literal substring search over downloaded
  sender/recipient headers, subject and available body text, across folders, including
  new simulated Sent copies. Missing
  bodies are not searched; known headers still are. Drafts are excluded. Matches
  use unique message IDs. Clear restores the previous folder; selecting a folder
  leaves search. Advanced query syntax and regex are unavailable; all input,
  including syntax-looking characters, is treated literally.
- **Connection preview** switches simulated online/offline states without clearing
  selection, search or composer input. Reading, search, templates and drafts stay
  available. In simulated offline mode, Send and provider-style actions are disabled;
  Send explains that it requires a connection. Returning online never submits
  automatically. No connection is made and there is no offline operation queue.
- In simulated online mode, **New folder** works without a message selection.
  **Move**, **Delete to Trash** and **Mark read/unread** require an ordinary message;
  local drafts use the composer instead. Refresh remains unavailable in both modes.
  Opening a message still does not change its read status. Explicit changes update
  the shared message and each folder's total/unread counts immediately.
- Move uses a destination dialog and keeps the message ID. In a folder it removes
  that folder membership and adds the destination, preserving other memberships;
  from search it replaces all memberships with the destination. An unchanged
  destination creates no duplicate. Drafts is excluded. Cancellation changes nothing.
- Delete removes all existing memberships and places the message in Trash, keeping
  its content and ID. Delete is disabled for messages already in Trash, including
  search results. There is no permanent deletion; Move can take a message out of Trash.
- Folder names are trimmed and Unicode NFC-normalised. Names must be nonempty and
  unique ignoring case; internal spaces remain significant. Slashes, backslashes
  and control characters are rejected. All folders are flat. Cancellation makes no
  change; a created folder is immediately available in the folder list and Move.

Tab / Shift+Tab move between controls; arrows navigate lists. Folder → message list
→ reading body are consecutive stops, followed by search controls. Composer labels
have Alt-key access, body text scrolls, Ctrl+S saves, and Escape requests closing.
Long list cells have tooltips and narrow message panes scroll horizontally.

The client session guide and blank findings table are in **CLIENT_REVIEW.md**.
This is early usability feedback for preparing the Test Plan, not acceptance
evidence for the complete application's requirements.

## Code map and boundaries

| File | Responsibility |
| --- | --- |
| `sigma_mail/__main__.py` | Qt startup; injects the repository and fictional sender into the mailbox controller. |
| `sigma_mail/models.py` | Qt-independent immutable models, ContentResult cases, draft/template models and repository protocol. |
| `sigma_mail/memory_repository.py` | Fictional data/templates, stable-ID reads, literal search and temporary draft storage. |
| `sigma_mail/controller.py` | Folder/message/search state, composer ownership and simulated-mode propagation. |
| `sigma_mail/widgets.py` | Mailbox presentation, controls and signals carrying IDs or user input. |
| `sigma_mail/composer.py` | Separate composer fields and confirmation dialogs; no repository access. |
| `sigma_mail/composer_controller.py` | Reply/forward preparation, draft saving/dirty tracking, template application and close decisions. |
| `sigma_mail/validation.py` | Syntax-only parsing/checks for recipients and subject controls; no network. |
| `tests/test_mailbox.py` | Existing mailbox, identity/content, keyboard and startup checks. |
| `tests/test_prototype.py` | Draft, prefill/BCC, template/dialog, search and simulation checks. |
| `tests/test_actions.py` | Recipient/subject validation, simulated submission, mailbox actions, counts, cancellation and offline guards. |
| `AGENTS.md` | Authorised scope and ongoing formatting/boundary guidance. |

Widgets receive models and emit user intent; controllers access the injected
repository. IDs stored in Qt `UserRole` identify records. `FolderMembership` remains
separate from message identity; saving a draft updates one ID and membership.
Available, missing and failed body reads retain separate ContentResult cases.

The repository contract contains only operations used now: mailbox reads, literal
search, read/save drafts, predefined templates, simulated submission, moving to a
folder/Trash, flat-folder creation and explicit read flags. Controllers enforce
simulated connectivity; the repository owns state changes and stable-ID lookups.
Submission is idempotent by draft ID in this session. It validates syntax before
changing any data, removes draft membership, and adds a clearly marked simulated
Sent entry. Reads/writes run synchronously only because
the dataset is small and in memory. Future SQLite/service work must queue operations
to resource-owning workers, return snapshots/results to the GUI thread, reject stale
selection results and wire shutdown. Replacing memory calls with blocking storage
calls in the current callbacks would not satisfy that future design. No workers,
real storage, network requests, real sending, ML or subsequent increment are implemented.

## Supported recipient syntax

Use **commas** between addresses in To, CC and BCC, for example:

```text
daniel.frost@example.org, "Dybdal, Frederik" <frederik.dybdal@example.org>
```

Display names are parsed as structured mailboxes, so the comma inside a quoted name
is preserved. Semicolon separators, address-group syntax and trailing/empty list
entries are unsupported. This prototype accepts ASCII dot-atom local parts (including
ordinary plus tags) with ASCII dotted DNS-style domains. Domain labels cannot have
underscores or start/end with a hyphen. Local parts with spaces, internationalised
mailbox names and IP-literal domains are outside this documented subset.

Validation uses Python's [structured address parser](https://docs.python.org/3.11/library/email.headerregistry.html)
with defect checks plus explicit local-part/domain/length checks, rather than trusting
the tolerant parser alone. Every supplied address is checked. `james.com`, `james@`,
`@example.org` and malformed CC/BCC values block submission. At least one recipient
across To/CC/BCC is required; optional empty fields are valid. Recipient fields and
subject reject line breaks/control characters, including decoded display-name
controls. Body text may be multiline. This is syntax validation only: there are no
DNS checks or claims that a recipient mailbox exists. Saving drafts bypasses send
validation and retains unfinished input.

## Development checks

```powershell
Set-Location -LiteralPath 'D:\School\software teknologi\SigmaMailClient'
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m black sigma_mail tests
.\.venv\Scripts\python.exe -m black --check sigma_mail tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q sigma_mail tests
.\.venv\Scripts\python.exe -m pip check
```

Checks on 4 November 2026 use Python 3.11.8, PyQt6 6.11.0 and Qt 6.11.2:

- **Automated:** 40 unittest checks pass. Coverage includes original mailbox
  behaviour, stable/shared IDs, content cases, draft save/reopen/edit/reset, discard
  preservation, failed-save preservation, Reply-To/From/quotation/references/BCC,
  template replacement/cancellation, unchanged recipients/source templates,
  literal search/no results/coverage, simulated-mode preservation, malformed
  recipients in every field, injection controls, quoted display names, empty
  subject/body, incomplete draft saving, one Sent entry per snapshot, removal of
  unsent drafts, offline send/mutation guards, stable-ID Move/Trash, folder-name
  rejection, counts and explicit read/unread changes. Existing mailbox/template
  behaviour remains covered. Real Qt template and cancelled Move/folder dialogs
  are exercised offscreen, alongside mocked close decisions. The startup check
  enters and exits the actual Qt event loop.
- **Formatting/imports:** Black was applied to Python sources/tests, its check
  passes, byte-compilation/import checks pass and `pip check` reports no conflicts.
- **UI rendering:** offscreen Qt renders of mailbox/reading, reply/composer, saved
  drafts, search/no results, missing-body/empty-folder states, template/close dialogs
  and minimum window sizes were visually inspected for the earlier increment.
  For this update, recipient/BCC errors, simulated Sent/success, offline composing,
  accepted folder/Move dialogs, moved/read/Trash counts and minimum sizes were
  rendered and visually inspected. The offscreen platform has no
  automatic system fonts, so these render checks explicitly registered local
  Segoe UI regular/bold fonts. Generated images are in ignored `.qa/`.
- **Native desktop:** the application was launched and its titled window found.
  Native screen capture reported `window capture timed out`; after refreshing the
  window, the retry reported user input in that window, so native automation stopped.
  Live native appearance and interaction are **not verified** by offscreen renders/tests.

Still check manually on the group's Windows 10/11 machines: native font/DPI sizing,
keyboard and mouse navigation, divider dragging, scrolling, Ctrl+N/Ctrl+S/Escape,
draft reopening and close choices, template Replace/Cancel, validation focus,
simulated Sent, folder/Move cancellation, Trash/read flags and preserving work
while switching simulated modes. Run the client tasks without coaching and
record actual findings; no client feedback or full-system acceptance result is
claimed here.

## De vigtigste kodeveje (dansk)

Ved valg af en mail sender vinduet mailens faste ID til `MailboxController`.
Controlleren henter indholdet fra repositoryet og giver resultatet tilbage til
vinduet, som viser tekst eller en tydelig besked om manglende indhold/lagerfejl.

Når du skriver, svarer eller videresender, åbner controlleren et separat
`ComposerWindow` med en `ComposerController`. Den forbereder felterne, holder styr
på ændringer og gemmer kladden i hukommelsen under samme ID. Genåbning henter den
gemte kladde; lukning med ændringer giver valget Gem, Kassér eller Annullér.

Ved brug af en skabelon beder controlleren om bekræftelse, hvis emne eller tekst
allerede er udfyldt. Kun emne og tekst erstattes; modtagerne bevares. Søgning sender
den bogstavelige tekst til repositoryet og viser fundne mail-ID'er. Simuleret
online/offline styrer adgangen til de simulerede handlinger, mens indhold og kladder
bevares. Simuleret afsendelse validerer modtagerne og emnet, gemmer én Sent-kopi og
fjerner den usendte kladde. Mapper, flytning, Trash og læsestatus ændres i repositoryet;
controlleren opdaterer derefter lister, tællere og valg. Intet sendes til en server.
