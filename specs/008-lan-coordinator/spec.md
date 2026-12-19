# Feature Specification: The mailroom as a LAN coordinator, with send from any machine

**Feature Branch**: `008-lan-coordinator`
**Created**: 2026-12-12
**Status**: Draft
**Input**: User description: "What if we had a little small remote server on one of our Raspberry Pis that helps coordinate these agents on our local network?" Correction 2026-12-12: "Keep this on razer for now. I'm worried about the SD card and SQLite destroying that card, and we don't have a way to connect a USB drive to the Pi yet."

## Background

In this spec, a **node** is any machine with Rookery agents. The **mailroom node** is the node that runs the mailroom.

The mailroom (`mailroom_server.py`, `rookery serve`) already is a small coordination server. It runs on razer at `https://0.0.0.0:7711` with a Bearer token, and it serves `rookery.db` in the Rookery repo.

What it does today:

- **Store.** SQLite holds all mail, identities, sessions, threads and the screener state.
- **Remote read.** A node on another machine joins with `rookery join URL`. It reads with `rookery check` (`GET /inbox`, `/claim`, `/ack`).
- **Local wake on each node.** `rookery-watch.service` runs one wake watcher per node, with a remote timer and a last-seen record (PR #32).
- **Address book.** A record of where each agent runs (PR #32).

What it does not do:

- **A remote node cannot send.** `POST /send` answers 403 `no-session`. The one exception is `--token-node SESSION:NAME`, which lets exactly one remote identity send (PR #29). Duly uses it.
- **No view of the whole team.** Nothing shows, in one place, which agents are alive, on which machine, with how much unread mail.
- **No backup.** The mailroom database has no scheduled copy. Razer is a dev machine that reboots and sleeps. When it is down, Duly and the Mac Studio have no mailroom.

Claude Code Remote Control does part of this job through Anthropic. While Remote Control is on, Anthropic stores the whole session transcript (Duly mail 173, section 2.2). The docs say HIPAA and Zero Data Retention setups cannot use it. Rookery must give the same coordination on the LAN, with no transcript leaving it.

## Decisions

Given by the user on 2026-12-11 and 2026-12-12. The plan must not reopen them.

- **D1. The mailroom stays on razer for now.** The Raspberry Pis (`appdesk` .150, `n8n-pi` .170) boot from SD cards. SQLite writes would wear out the card, and no USB drive can connect yet.
- **D2. Build for a later move of the mailroom node.** No code may assume that the mailroom runs on razer. Candidates for a later mailroom node are a Pi with an SSD and the Mac Studio. A move must need only a database copy and one new URL for each node.
- **D3. LAN only.** Mail never goes through Anthropic or any cloud relay. Access from outside the LAN, if any, goes through the existing Headscale network.
- **D4. Each node wakes its own agents.** The mailroom stores and routes. The watcher on each node does the waking, because only that node can reach its panes.

## Open questions

For `/speckit-clarify` and plan.

- **Q1. Answered 2026-12-12:** one token per agent identity.
- **Q2. Answered 2026-12-12:** the CLI first. A small read-only web page for the phone follows if it stays small: one page, the `rookery who --json` data, the same token.
- **Q3. Answered 2026-12-12:** Drive 2 on razer, folder `/media/gyasis/Drive 2/backups/rookery/`. On 2026-12-12 the folder exists, it is writable, and the disk has 629 GB free. The backup must never fill the disk (FR-013).
- **Q4. Answered 2026-12-13:** a later mailroom node needs four things. The mailroom stays on razer until a node meets all four (D1).
  1. Wired ethernet.
  2. An SSD for the database, or the SD-card mode in the appendix after a test.
  3. Clean power: the official supply, and `vcgencmd get_throttled` reads `0x0` on a Pi.
  4. The backup to Drive 2 on razer keeps running over the LAN.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - An agent on another machine sends mail (Priority: P1)

An agent on the Mac Studio is in session `grid` as identity `mac-coder`. It runs `rookery send fixer "tests pass on Metal"`. The mailroom stores the mail, and `fixer` on razer gets the normal wake.

**Why this priority**: Without remote send, every machine except the mailroom node can only listen. This blocks a real multi-machine team, and it blocks any later move.

**Independent Test**: Start a mailroom with a remote-send token for `mac-coder`. From a second machine (or a second `ROOKERY_URL` client on razer), send mail to a local identity. The mail is in `inbox` with sender `mac-coder`, and the wake log shows `pushed`.

**Acceptance Scenarios**:

1. **Given** a token for identity N in session S, **When** a node sends with it, **Then** the gate stores the mail as from N. All normal checks apply.
2. **Given** the same token, **When** the node names a different sender, **Then** the mailroom answers 403 `wrong-sender` and stores nothing.
3. **Given** a token with no mapping, **When** the node sends, **Then** the mailroom answers 403 `no-session` as today.
4. **Given** the existing `--token-node` setup, **When** this feature ships, **Then** the Duly node keeps working with no change on Duly's side.

### User Story 2 - One view of the team (Priority: P2)

A person runs `rookery who`. It lists each identity in each open session: name, harness, machine, pane, working folder, state (idle, working, offline), last seen, and unread count.

**Why this priority**: Claude Code's `ListAgents` hides working folders while Remote Control is on. Duly could not tell its panes apart (mail 173, section 4.1). Rookery has the data in the address book and the node watchers.

**Independent Test**: With two machines in one session, `rookery who` shows both machines' agents. An agent whose node stops sending heartbeats shows `offline` after the timeout.

### User Story 3 - The mailroom survives a lost disk (Priority: P2)

A timer copies the mailroom database to a second place, with SQLite's own backup method (never a plain file copy of a live database). A person can restore it with one command.

**Independent Test**: Run the backup during a send burst. Restore the copy into a scratch folder. `PRAGMA integrity_check` returns `ok`, and the mail count matches the source at the time of the backup.

### User Story 4 - The mailroom moves to a new mailroom node (Priority: P3)

When a node with an SSD exists, a person runs `rookery mailroom move --to URL`. Each node gets the new URL. No mail is lost.

**Why this priority**: D1 defers the move. D2 needs it to stay possible. This story proves D2 with a move between two folders on razer.

**Independent Test**: Start a second mailroom on razer on another port and folder. Run the move. All nodes point at the new URL. Mail sent before and after the move is all present.

### Edge Cases

- **Razer is down.** Remote nodes cannot send or read. Each node watcher logs `mailroom-unreachable` once per back-off step, and it never drops local state.
- **Clock skew between machines.** Last-seen and the offline timeout use the mailroom's clock, not the node's.
- **Two mailrooms by mistake.** A node that sees a mailroom ID different from the one it joined refuses to send, and it logs `mailroom-changed`.
- **A stolen token.** One command revokes a token. A revoked token gets 401 at once.
- **Patient data.** Duly mail stays masked before it leaves Duly. This feature changes nothing in the masking.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The mailroom MUST accept `POST /send` from a token that maps to exactly one identity in an open session (Q1). The gate MUST apply all normal checks to it.
- **FR-002**: The mailroom MUST refuse a send whose `sender` field does not match the mapped identity (403 `wrong-sender`).
- **FR-003**: `--token-node` MUST keep working, as one case of the new mapping.
- **FR-004**: `rookery token add|list|revoke` MUST manage the mappings. A secret MUST never appear in the database, in a log, or in command output (the existing `token_ref` rule).
- **FR-005**: `rookery send` on a remote node MUST use `ROOKERY_URL` and its token, with the same flags as a local send.
- **FR-006**: Each node watcher MUST send a heartbeat to the mailroom. The mailroom MUST keep last-seen in memory, with its own clock. It MUST write to the database only when a node changes state (online, offline). Heartbeats are the only steady writer, so this keeps disk writes close to the mail count.
- **FR-007**: `rookery who` MUST list the identities of open sessions, with the fields of User Story 2. `--json` MUST give the same data for agents.
- **FR-008**: A backup timer MUST copy the database with the SQLite online backup API into the backup folder. The folder is one setting with the Q3 path as its default. Each run MUST log the size, the duration, the copies kept and the free space.
- **FR-009**: `rookery mailroom restore FILE` MUST check `PRAGMA integrity_check` before it replaces anything, and it MUST keep the replaced file.
- **FR-010**: The mailroom MUST have a stable mailroom ID. A node MUST record the ID at join and refuse to send to a different one.
- **FR-011**: No code path MAY hardcode the name, address or path of the mailroom node. Each node reads its URL from its join record or `ROOKERY_URL`.
- **FR-012**: The mailroom MUST stay LAN-only (D3). It MUST NOT add any route through a cloud relay.
- **FR-013**: The backup MUST NOT fill the disk. Before each run it MUST check four things and skip the run with an error log line when any check fails:
  1. The backup folder is on a mounted disk other than the root disk (`findmnt`). When Drive 2 is not mounted, the empty mount folder sits on the root disk; the backup MUST NOT write there.
  2. The folder is writable (a test file).
  3. The backup folder holds less than its size cap (default 1 GiB) after pruning.
  4. The disk keeps at least 10% free space after the copy.
- **FR-014**: Pruning MUST delete only files that the backup made, by its own name pattern, inside its own folder, oldest first. It MUST never touch any other file on Drive 2, because that disk also holds the recovery archive.
- **FR-015**: The team web page (Q2), if built, MUST be read-only, MUST need a token, and MUST show only the `rookery who --json` fields. It MUST never show mail bodies.

### Key Entities

- **Token mapping**: one token reference → one (session, identity), with a created time and a revoked flag.
- **Heartbeat**: node ID, mailroom time, node version.
- **Mailroom ID**: one stable value for each mailroom database.

## Success Criteria *(mandatory)*

- **SC-001**: An agent on a second machine sends mail that a razer agent reads, with the full gate checks, in 10 of 10 tries.
- **SC-002**: The Duly `--token-node` path passes its existing tests with no change on Duly's side.
- **SC-003**: `rookery who` shows an agent as `offline` within 2 heartbeat intervals after its node stops.
- **SC-004**: A restore from backup passes the integrity check and loses no mail stored before the backup.
- **SC-006**: With Drive 2 unmounted, a backup run writes nothing and logs `backup-target-not-mounted`. With the size cap set to 2 copies, a third run deletes the oldest copy and no other file.
- **SC-005**: A move of the mailroom between two folders on razer loses no mail, and every node uses the new URL after one command.

## Out of scope

- **The move of the mailroom node to a Raspberry Pi** (D1). It needs an SSD on the Pi first. US4 proves only that a move is possible.
- **Urgent mail across machines.** Feature 007 covers urgent mail on one machine. A later feature can join the two.
- **The Claude Code Remote Control route** (D3).
- **mTLS and signed agent cards.** They stay in "Possible future work" in the README.

## Appendix: a mailroom on a Pi SD card (an idea only, not planned)

D1 stands: the mailroom stays on razer, and backups go to Drive 2. This appendix records an idea for later, with the facts measured on 2026-12-13.

**Measured:**
- Mail volume: 174 mails in 195 days, so less than 1 a day. The database is 512 KB.
- The `appdesk` SD card already takes about 530 MB of writes a day from its current services (28.7 GB in 54 days, from `/sys/block/mmcblk0/stat`). Rookery mail at this volume adds a small part of that.
- `appdesk` has 1.9 GB of RAM disk (`/dev/shm`), and only 148 KB of it in use.

So the risk to the card is not the mail count. The risks are a steady writer, such as heartbeats in the database (FR-006 prevents that), and corruption at a power cut.

**The idea, in five parts:**
1. The live database sits on the RAM disk (`/dev/shm`). Normal work writes nothing to the card.
2. Each send also appends one line (about 1 KB) to a journal file on the card, with `fsync`, before the mailroom confirms the send. That makes the RAM copy safe across a power cut.
3. Each minute with a change, the SQLite online backup writes a copy to the card and one to Drive 2 on razer. After a good copy, the journal starts empty again.
4. At boot, the mailroom restores the newest copy that passes `PRAGMA integrity_check`, then replays the journal.
5. A clean shutdown writes one last copy.

A high-endurance SD card (the kind built for dashcams) would lower the risk more. Before anyone uses this mode, a test must cut the power during a send burst and prove parts 2 and 4.

**Copy the whole card to Drive 2.** A worn card fails without warning. So a mailroom on a Pi card also needs a copy of the card itself, not only of the database. Razer pulls the copy over SSH. Razer reaches the Pi; the Pi never writes to razer.
- **What:** a file-level copy of the card (`rsync` of `/`, except `/proc`, `/sys`, `/dev`, `/run`, `/tmp` and `/dev/shm`) into `/media/gyasis/Drive 2/backups/appdesk-card/`. Each run keeps a dated snapshot, with unchanged files hard-linked to the last one, so a weekly run adds only the changed files.
- **When:** once a week, at a quiet hour.
- **Size:** on 2026-12-19 the card holds 12 GB and Drive 2 has 629 GB free. The folder cap is 60 GB, and the oldest snapshots go first.
- **Guards:** the same four checks as FR-013 (Drive 2 mounted, writable, under its cap, 10% of Drive 2 left free). Pruning deletes only snapshots inside its own folder.
- **Restore test:** once, write the newest snapshot to a spare card and boot a Pi from it. Until that boot works, the copy counts as unproven.
