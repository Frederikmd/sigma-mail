# Σ Mail

## Local spam classifier

The selected experiment export is epoch 2 at
`E:\Machine Learning\distilbert-email-experiment\runs\full\model`.
Its saved DistilBERT uncased tokenizer, label mappings (0 = Not spam, 1 = Spam),
and threshold 0.5 are used with CPU eager inference. The adapter imports the
experiment's `preprocessing.py` and calls its `encode_body`, including NFKC,
whitespace normalization and the 255/127/128 token excerpts within 512 tokens.
The existing experiment virtual environment supplies PyTorch 2.6.0 and
Transformers 4.51.3. Configure these paths before starting from the repository root.

```powershell
$env:SIGMA_MAIL_SPAM_MODEL = 'E:\Machine Learning\distilbert-email-experiment\runs\full\model'
$env:SIGMA_MAIL_SPAM_PYTHON = 'E:\Machine Learning\distilbert-email-experiment\.venv\Scripts\python.exe'
$env:SIGMA_MAIL_SPAM_PREPROCESSING = 'E:\Machine Learning\distilbert-email-experiment\preprocessing.py'
.\.venv\Scripts\python.exe -m sigma_mail
```

Refreshing Inbox downloads both Gmail Inbox and the Gmail Spam mailbox identified
by IMAP's `\Junk` attribute. Gmail's label is kept separate from the local spam
decision. Local Inbox shows mail classified as Not spam, whitelisted mail, and
unclassified Gmail Inbox mail. **Gmail Spam (unclassified)** keeps unclassified
Junk mail in its original context. **Spam (local)** shows mail classified as Spam
or manually marked as spam. These local decisions do not change Gmail membership.

The separate CPU process uses local files only and has a 120-second deadline per
batch. Missing dependencies, weights or inference failures leave mail readable
and report that filtering is unavailable. Body extraction prefers usable plain
text, falls back to visible HTML text, and excludes attachments and nested emails.
Oversized bodies remain unavailable for classification.

Proposed improvement: evaluate sender reputation separately before considering
whether to add it to the spam model.

**Sender whitelist** adds or removes one parsed address at a time. Matching keeps
the local part exact and normalizes the domain. Whitelisted senders bypass inference.
Removal affects future classification.
Select mail and use **Mark as spam** or **Mark as not spam** to correct it locally.
Manual labels survive refresh and restart. Gmail mailbox membership is unaffected.
The experiment's synthetic meeting example is a known false positive.

Weights, training data, experiment caches and personal input files stay outside
this repository. Git ignore rules also exclude common model and experiment artifacts.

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
   the password in Windows Credential Locker. Otherwise it lasts for this session.
3. Select **Refresh** again and verify that the seeded message appears exactly once.
4. Close Σ Mail completely, disconnect Windows from the network and launch it again
   with the same command. Select the message in **Offline cache** and compare the
   headers and body. Leave Windows disconnected for the draft check below.

## Search downloaded mail

Use **Basic** to search sender and recipient names and addresses, including
available CC and BCC, or available body text. Basic treats characters such as
`.` and `*` literally. Search covers cached Gmail mail across folders and local
Sent copies. Drafts are excluded. Search works offline, with results limited
to mail and bodies stored on this device. **Incomplete cache** indicates that
some cached messages have no searchable body.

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
