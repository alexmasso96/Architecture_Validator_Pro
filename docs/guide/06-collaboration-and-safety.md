# 6. Collaboration & Safety

[← Test Design](05-test-case-design.md) · **Collaboration & Safety** · [Next: AI Test Generation →](07-ai-test-generation.md)

---

Architecture data is often shared across a team and used for sign-off, so the tool has several features dedicated to not losing work and not stepping on each other.

## Edit modes & file locking

As covered in [Getting Started](01-getting-started.md), a project is opened either **view-only** or **for editing (exclusive)**:

- Opening **for editing** acquires a lock on the project file.
- Anyone else who opens it sees that it's locked and **who holds the lock**, and can still open it view-only to browse safely.
- If the lock was left behind by a session on another PC that has stopped, try to open the project for editing, keep the app open, and try again after about 10 minutes. The app frees the lock once it has seen no heartbeat from that session for that long, measured on your own PC. On a shared project, the Sync Worker has usually done this watching already (see [Shared Projects & Sync](13-shared-projects-and-sync.md)).
- A banner appears if the lock is lost (e.g. taken by another user) — the session drops to view-only so you can't clobber their work.

View-only isn't just a disabled toolbar: it's enforced **server-side** (the worker opens the database read-only), so a browsing session physically cannot write.

## Sharing a project on a NAS

A team can keep a project on a network share. The **Sync Worker** keeps each person's local copy and the shared copy in step, so everyone works from their own disk. See [Shared Projects & Sync](13-shared-projects-and-sync.md).

## Saving

Edits are kept in the open project and written to disk when you click **Save** in the title bar (enabled only in an editable session). Because the `.arch` is a single SQLite file with per-block content encryption, saves are fast — there's no decrypt-to-temp / re-encrypt-the-whole-file step.

## Master password & encryption

A project can be protected with a **master password**. The `.arch` is a plaintext SQLite container in which only sensitive content is encrypted, each category under its own key. The master password is required to open an encrypted project and to **unfreeze a baseline**. Legacy whole-file-encrypted projects are migrated to the current format automatically on first open.

## Change history (ASPICE-friendly)

Every modification to the architecture is recorded in a read-only **change log** — what changed, when, who did it, and in which model and release. Open it from the Workspace inspector with **Port history…** (for the selected port) or **Model history…** (for the whole model):

![Change history](../../Media/images/history.png)

The log is **release-scoped**, obfuscated at rest, and protected by an **append-only HMAC hash-chain**, so edits, deletions, or reordering are detectable. That gives you the traceability process standards like ASPICE expect, without any extra bookkeeping on your part.

---

## Logs

When something is slow or goes wrong, a log shows why. Set a **log folder** in **Preferences → Paths**. From then on, the app writes text files into a folder per day:

| File | What's in it |
|---|---|
| `…_app.log` | One per start of the app: what you clicked, every request with its duration, every import and test with its steps, errors, and moments when the window didn't react. It also describes the project: ports, symbols and source per release, how well the ports match, and what the Code Map and the Test columns found. |
| `…_ai_<model>.log` | One per AI answer: the instructions, the conversation, each lookup with its result, and the answer. |
| The others | Everything sent to winIDEA: see [Target Tests](15-target-tests.md#logs). |

Send the day's folder along when you report a problem. The files aren't encrypted. They hold names, paths, your changes and code the AI read. Passwords and keys are left out, but look through the files before you give them to someone. Use a folder on your own disk. If the folder can't be reached for a while, the app keeps the entries and writes them later; **Preferences → Paths** says so. The setting is for this computer and all projects. Empty it to stop logging.

---

That's the core tour. The next chapters cover the AI, Code Map, Change Log, and Test Injection views. 🎉

[← Test Design](05-test-case-design.md) · [Guide home](README.md) · [Next: AI Test Generation →](07-ai-test-generation.md)
