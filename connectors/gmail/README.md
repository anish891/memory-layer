# memory-layer-gmail

Import the Gmail threads you choose into [memory_layer](../../README.md), so an agent
starts a conversation already knowing what a customer told you by email: their new
address, the plan they switched to, what you promised them and by when.

Every memory it creates goes through memory_layer's normal write path. That means it is:
- screened for card, Aadhaar and PAN numbers and health details;
- compared with what's already known;
- traced to the exact email it came from;
- undone with one call if an import was a mistake.

## What it reads and sends

- **Only threads matching your Gmail search** (`--query "label:customers"`), and only for
  **people in your people file** (`email,user_id`). Threads with no listed person are
  skipped.
- In each thread:
  - **The person's own messages** are sent as theirs (`user`).
  - **Messages from your mailbox or `--our-domain`** are sent as your side (`assistant`), so
    promises like "we'll send the invoice by Friday" become commitments with a due date.
  - **Anyone else's messages are left out.** With `--include-others` they are sent as
    `external`, which memory_layer holds unconfirmed until someone confirms them.
  - **A From address is trusted only if Gmail authenticated it** (DMARC passed, or a
    DKIM signature from the sender's own domain), or the message was sent from your
    mailbox. Anyone can write the person's address, or one at your domain, in From;
    such a message is sent as `external`, so what it claims is held for confirmation.
- **Only the new text of each email:** quoted replies, signatures and attachments are cut
  off.
- **No addresses or subjects reach memory_layer.** The ids it sends are a hash of your
  mailbox and Gmail's own thread and message ids.
- **Read-only access** (`gmail.readonly`). The refresh token is saved to
  `~/.config/memory-layer-gmail/token.json`, readable by you only.

## Set up

1. **Create an OAuth client** in your own Google Cloud project:
   1. Enable the Gmail API.
   2. Configure the OAuth consent screen (add yourself as a test user).
   3. Create an **OAuth client ID** of type **Desktop app** and download its JSON.
2. **Install and sign in:**

   ```bash
   uv tool install ./connectors/gmail   # or: uv pip install -e connectors/gmail
   memory-layer-gmail auth --client-secret client_secret.json
   ```

3. **Write the people file** (`people.csv`):

   ```csv
   email,user_id
   asha@example.com,acme:asha
   ravi@example.com,acme:ravi
   ```

4. **See what would be imported, then import:**

   ```bash
   export MEMORY_LAYER_API_URL=http://localhost:8000 MEMORY_LAYER_API_KEY=mr_...
   memory-layer-gmail sync --people people.csv --query "label:customers newer_than:90d" \
       --our-domain acme.com --dry-run
   memory-layer-gmail sync --people people.csv --query "label:customers newer_than:90d" \
       --our-domain acme.com
   ```

Run `sync` again whenever you like (from cron, say):
- Threads that haven't changed since the last sync aren't fetched again.
- When a thread has new replies, only the new messages are extracted.
- Each run prints a summary.

## Undo an import

```bash
# one thread (source ids are in GET /imports?user_id=acme:asha)
curl -X POST $MEMORY_LAYER_API_URL/imports/revert -H "Authorization: Bearer $MEMORY_LAYER_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"user_id": "acme:asha", "source_id": "gmail:3f2a9c1d0b7e:18c1...", "reason": "wrong person", "dry_run": false}'
# everything Gmail taught about a person: "kind": "gmail" instead of "source_id"
```

Revert is a dry run unless `dry_run` is false. It restores what the import replaced, and
is written to the audit log like any other change.

## When someone asks to be forgotten

1. **Remove them from the people file first**, so later syncs stop sending their
   threads at all.
2. Forget them in memory_layer (`POST /scopes/{user_id}/forget`).

Messages imported before the forget are not brought back even if you skip step 1:
memory_layer keeps a hash of each imported message id, and a later sync of the same
thread skips those (the import response counts them as `forgotten_messages`). New
messages in their threads would still be imported, which is why step 1 comes first.

## Google's terms

Gmail and Drive are read with Google's restricted scopes, and Google's API Services
User Data Policy (Limited Use) limits passing that data to third parties and using it
to train AI models. What this connector sends is extracted by your memory_layer server's
LLM, so pick a provider whose terms fit (production mode refuses free models). Use an
OAuth client of your own; publishing a shared one needs Google's verification. See
[Privacy for deployers](../../docs/privacy-for-deployers.md#connectors-and-google-data).

## Cost

Each new email message goes through memory_layer's extraction, which is one LLM call per
import plus one per fact that resembles an existing memory. Start with a narrow `--query`
and `--limit`, and use `--dry-run` to see how many threads match.
