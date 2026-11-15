# Σ Mail

Σ Mail is a PyQt6 email client. This increment downloads Gmail Inbox messages over
read-only IMAP with TLS and saves headers and supported plain-text bodies in SQLite.
The app opens the local Inbox and saved drafts on startup, including when the
network is unavailable.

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

The default SQLite cache is in the Windows local application data directory for
Σ Mail. Each cache file belongs to one account. Use
`.\.venv\Scripts\python.exe -m sigma_mail --cache PATH` for a separate test profile and
reuse that path for the offline restart. The cache contains mail and drafts in
readable form.

Refresh scans Inbox in batches. HTML-only bodies, attachments and bodies of messages
larger than 2 MiB are outside this increment. Messages removed from Gmail Inbox remain
readable from the cache and are marked **Cached only** after a complete refresh.

Run `.\.venv\Scripts\python.exe -m sigma_mail --demo` to open the original fictional
prototype with simulated actions. Its drafts and changes reset on exit.
