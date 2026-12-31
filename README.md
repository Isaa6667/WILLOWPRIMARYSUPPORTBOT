# Business Modmail

A private support desk for Discord. It runs as either a modmail bot or a ticket bot, chosen with one setting.

This guide is for you, the operator. Clients never need these files: they only see the bot in Discord. One installation serves one client. All wording, colours, departments, opening hours and behaviour come from a single configuration file.

## Features

- Two modes: private modmail, or ticket channels opened from a button
- A public support message with live status, information and rules, in both modes
- Departments with their own staff roles and channel categories, and transfers between them
- Replies by command or by typing in the ticket channel, internal notes, tags (ready-made replies) and attachments
- One open ticket per person, with a wait between tickets and a choice of which roles are notified
- Assignment, priorities and first response alerts that respect business hours
- Out-of-hours replies, inactivity reminders and automatic closing
- Transcripts that can be read inside Discord. Staff and the customer get the same one, and internal notes are kept in a separate staff file
- Messages that a customer deletes are marked for staff
- Customer ratings, recorded in the log channel

## Installation

Requires Python 3.10 or later.

1. In the [Discord Developer Portal](https://discord.com/developers/applications), create an application. Its name and picture are what customers see.
2. Under **Bot**, enable **Server Members Intent** and **Message Content Intent**, then reset and copy the token.
3. Install the bot:

   ```powershell
   python -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   Copy-Item .env.example .env
   ```

4. Put the token and server ID in `.env`. Under `server` in `config.yaml`, set `role_ids` for every department, or a `support_role_id` that sees them all, and `panel_channel_id` for the public support message (required in tickets mode, optional in modmail).
5. Start it with `.venv\Scripts\python main.py`. The log shows an invite link. Use it to add the bot to the server.

The bot then creates the ticket category and private log channel, posts the support message, and registers its commands. It repeats these checks at every start, and the log explains anything that needs correcting.

## Choosing a mode

Set `mode` in the configuration file and restart.

| | `modmail` | `tickets` |
| --- | --- | --- |
| Customer starts by | Messaging the bot | Pressing the button in the panel channel |
| Conversation happens in | Direct messages, relayed by the bot | A private channel shared with staff |
| Staff messages in the channel | Internal, unless `type_to_reply` is `true` | Seen by the customer |
| Internal notes | Shown in the ticket channel | Sent to the log channel |

Tickets already open when you switch finish in the mode they started in.

## Customising for a client

Edit `config.yaml`, or start from a preset by setting `CONFIG_FILE` in `.env`:

| Preset | Suited to |
| --- | --- |
| `presets/general.yaml` | Any business |
| `presets/ecommerce.yaml` | Online shops |
| `presets/software.yaml` | Software companies |
| `presets/professional-services.yaml` | Agencies, consultants and offices |

Mistakes in the file are explained at startup. The client's staff can manage tags themselves from Discord. For each new client, use a separate copy of the project with its own application, token and database.

Put a client's banner images in `assets/` and name them under `panel`. The text sections are listed there too.

## Demonstration outline

1. Before the meeting, put the prospect's name, colour and logo in the configuration file and restart.
2. From a second Discord account, message the bot (modmail) or use the contact button (tickets).
3. Show the ticket channel. Claim it, add an internal note, and send a tag.
4. Transfer it to another department, then close it.
5. Show the customer's transcript and rating request, and the transcript and staff notes in the log channel.

## Commands

Every command works with a slash or typed in chat, such as `/close` or `!close`. Change the symbol with `command_prefix`. Slash answers are private, while typed commands and their answers can be seen by everyone in the channel.

| Command | Purpose |
| --- | --- |
| `/reply`, `/note`, `/tag send` | Answer the customer, add an internal note or send a tag |
| `/assign`, `/transfer`, `/priority`, `/close` | Manage the current ticket |
| `/contact`, `/history` | Start a conversation or look up a customer |
| `/tag list`, `/tag add` | See the tags, or create and change one |
| `/status` | Update the public support status |
| `/block`, `/unblock` | Control who can open tickets |

In modmail mode, use the reply command to answer. Other messages in the ticket channel stay internal and are kept in the staff notes file. Set `type_to_reply: true` to send every staff message to the customer instead, except those that start with `internal_prefix`.

## Updating

Replace the project files and restart. Open tickets carry on: their buttons are refreshed, and direct messages sent while the bot was offline are passed on. Staff commands typed while it was offline must be sent again. Never run two copies with the same token, or every message is handled twice.

Keep the `data` folder between updates. On hosts that replace all files, point `DATABASE_FILE` at permanent storage. If the database is lost, open tickets are rebuilt from their channels, but history, tags added in Discord, ratings and blocked people are not.

## Data

Conversations are stored in `data/modmail.db`. Back up this file, and tell customers that conversations are recorded. Records are kept until you delete them. Transcripts list attachment names but do not contain the files, which are removed with the ticket channel.

## Tests

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```
