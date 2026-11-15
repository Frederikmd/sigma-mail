# Σ Mail prototype

Σ Mail is a PyQt6 email prototype with a three-pane mailbox and a separate composer.
It uses fictional data stored in memory. Online and offline modes are simulated, and
Send creates a simulated Sent copy. Drafts and all other changes reset when the app closes.

## Start in Windows PowerShell

Install Python 3.11, then run these commands from the repository root.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m sigma_mail
```

## What you can try

- Browse folders and read messages. Search message headers and available bodies with
  **Search mail**. Search includes simulated Sent copies and excludes drafts.
- Write an email, reply to a message or forward it. Try a predefined template, or save and
  reopen a draft during the same session.
- Use **Connection preview** to switch between simulated online and offline modes.
  In simulated online mode, try sending a draft, creating a folder, moving a message,
  moving it to Trash, or marking it read or unread. In simulated offline mode,
  reading, search and draft editing are still available.
