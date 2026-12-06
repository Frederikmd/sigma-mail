# Σ Mail

## Local spam classifier

Σ Mail loads the epoch 2 DistilBERT export from `sigma_mail/spam_model/`. It
uses the saved tokenizer, label mapping (0 = Not spam, 1 = Spam), and threshold
of 0.5. The app contains the inference preprocessing and uses its own Python
environment. The training project and environment variables are not needed
at launch.

For a fresh Windows x64 checkout, place the exported model files from
`runs/full/model/` directly in `sigma_mail/spam_model/`. Install the CPU runtime
once after setting up the app environment:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-spam.txt
.\.venv\Scripts\python.exe -m sigma_mail
```

Refreshing Inbox downloads both Gmail Inbox and the Gmail Spam mailbox identified
by IMAP's `\Junk` attribute. Gmail's label is kept separate from the local spam
decision. **Inbox** shows local Not spam decisions from either source.
**Spam** shows local Spam decisions from either source. **Needs review** is
visible when downloaded incoming mail is awaiting a local decision.
These views work offline and local decisions do not change Gmail membership.

Once a refresh is saved, mailbox actions are available while spam classification
runs in the background. The separate CPU process uses local files only and has
a 120-second deadline per batch. Missing dependencies, weights or inference
failures leave mail readable
and report that filtering is unavailable. Body extraction prefers usable plain
text, falls back to visible HTML text, and excludes attachments and nested emails.
Oversized bodies remain unavailable for classification.

Proposed improvement: evaluate sender reputation separately before considering
whether to add it to the spam model.

**Sender whitelist** adds or removes one parsed address at a time. Matching keeps
the local part exact and normalizes the domain. Whitelisted senders bypass inference.
Adding a sender also returns their existing model-marked spam to Σ Mail's Inbox.
Manual labels stay in place. Removal affects future classification.
Select mail and use **Mark as spam** or **Mark as not spam** to correct it locally.
Manual labels survive refresh and restart. Gmail mailbox membership is unaffected.
The experiment's synthetic meeting example is a known false positive.

The local model folder is ignored by Git, so a fresh clone needs a copy of the
export. Training data, experiment caches and personal input files stay outside
the app.

Σ Mail is a PyQt6 email client. It downloads Gmail mail over IMAP with TLS and
saves headers and supported bodies as text in SQLite. Cached folders and
local drafts are available after an offline restart. Connect or refresh online
to create Gmail folders and move messages.

The composer can also submit through Gmail SMTP over TLS. Gmail acceptance adds
the submitted snapshot to **Sent (local)**. The client checks Gmail's Sent mailbox
for the same Message-ID and reports confirmation separately. Refreshing Inbox can
check again if the copy was not visible. This check never resends the message.
Delivery is checked in the recipient's mailbox.

## Start in Windows PowerShell

Install Python 3.11, then run these commands from the repository root.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m sigma_mail
```

## What you can try

1. Use a dedicated Gmail test account. Enable 2-Step Verification and create a
   [Google app password](https://support.google.com/accounts/answer/2461835) if the
   account allows it. Seed Inbox from Gmail webmail or another account with a
   plain-text message titled "TP-02 Cache local-check" and body "Downloaded body local-check".
2. In Σ Mail select **Connect to Gmail** and enter the test account address and app
   password. This downloads Inbox. Select the seeded message and check the sender,
   recipient, subject, date and full body. The optional **Remember** checkbox stores
   the password in Windows Credential Locker. On the next launch, **Connect to Gmail**
   tries that saved password first. Unsaved passwords last only for the session.
3. Select **Refresh** again and verify that the seeded message appears exactly once.
4. Close Σ Mail completely, disconnect Windows from the network and launch it again
   with the same command. Select the message in **Offline cache** and compare the
   headers and body. Leave Windows disconnected for the draft check below.

## Search downloaded mail

Use **Basic** to search sender and recipient names and addresses, including
available CC and BCC, or available body text. Basic treats characters such as
`.` and `*` literally. Search covers cached Gmail mail across folders and
**Sent**. Drafts are excluded. Search works offline, with results limited
to mail and bodies stored on this device. **Incomplete cache** indicates that
some cached messages have no searchable body.

**Sent** combines messages submitted through Σ Mail with downloaded Gmail Sent
mail. Refresh fetches up to 100 of the newest Gmail Sent messages and keeps
older copies already in the cache. Gmail acceptance and confirmation in Gmail
Sent describe submission and mailbox state. Recipient delivery is separate.

Use **Advanced** for field-specific conditions and combinations.

- `sender:"alice"`, `recipient:"bob@example.org"` and `body:"review"` match
  literal text. Both modes normalize Unicode to NFC and ignore case for literals.
- `body:/meeting.*/` searches the body with a Python regular expression. `sender`
  and `recipient` also accept regex. Regex is case-sensitive unless the pattern
  changes it, for example `body:/(?i)meeting.*/`.
- Use uppercase `NOT`, `AND` and `OR` in that order of precedence. Parentheses
  override precedence. Example: `sender:"alice" AND (body:"review" OR body:/Q[0-9]/)`.
- Use `\"` for a quote and `\\` for a backslash inside quoted text. Use `\/`
  for a slash inside regex delimiters. Other regex escapes keep their Python meaning.

Use **Cancel search** or submit another query while a search runs. A cancelled,
invalid or failed search leaves the current view visible. Searches have a five-second
deadline, including worker startup. **Clear** returns to the previous folder.

## Try local drafts offline

1. With Windows disconnected, open Σ Mail using the launch command above.
2. Select **Write email**. Enter `unfinished@` in **To**, add a subject and body,
   select **Save draft**, and wait for **Draft saved on this device**.
3. Close the composer and exit Σ Mail completely. Launch it again with the same
   command and cache path while Windows is still offline.
4. Open **Drafts**, select the saved draft and choose **Open draft**. Verify the
   unfinished address and text are intact. Edit the body and save again. Check that
   Drafts still has one entry for that draft and that reopening shows the edited body.

These steps cover offline reading and draft persistence. The full TP-02 case also
checks folder changes and reconnection.

## Check Gmail sending

Connect the client to a dedicated Gmail test account A using its app password.
Open a second account B in Gmail webmail. Confirm B can receive mail from A.

1. **TP-01**. In **Write email**, enter `james.com` in **To**, leave **CC** and
   **BCC** empty, enter `TP-01 Draft` as the subject and `Keep this text.` as the
   body. Click **Send**. Check that the invalid recipient is highlighted, the
   composer stays open with every field intact, and **Sent (local)** gains no entry.
2. **TP-03**. In a new composer, address B and use a unique subject such as
   `TP-03 Round trip <tag>` and body `Outbound <tag>`. Click **Send** once.
   Check the Gmail acceptance status and the matching entry in **Sent (local)**.
   In B's webmail, open the message and check sender, subject and body.
3. In B's webmail, reply once with `Reply <tag>`. In Σ Mail, select **Refresh**,
   open **Inbox**, and verify the matching reply from B appears once. Refresh
   again and verify it still appears exactly once.

If the composer reports a rejection, correct the issue before sending again.
If it reports **Submission outcome unknown**, check Gmail Sent and the recipient
mailbox before deciding what to do. That draft remains locked across restart.
Any deliberate resend after review requires composing a new message. The client
makes one submission per attempt and never replays an uncertain attempt.

The default SQLite cache is in the Windows local application data directory for
Σ Mail. Each cache file belongs to one account. Use
`.\.venv\Scripts\python.exe -m sigma_mail --cache PATH` for a separate test profile and
reuse that path for the offline restart. The cache contains mail and drafts in
readable form.

Refresh scans the selected Gmail folder in batches. Attachments
and bodies of messages larger than 2 MiB are outside this increment. Offline,
messages previously removed from a Gmail folder can still appear as **Cached only**.

Run `.\.venv\Scripts\python.exe -m sigma_mail --demo` to open the original fictional
prototype with simulated actions. Its drafts and changes reset on exit.
