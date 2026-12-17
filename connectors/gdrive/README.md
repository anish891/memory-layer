# memory-layer-gdrive

Reads a chosen Google Drive folder into [memory_layer](../../README.md), read-only: the
first run reads the folder, later runs read only what changed, and files that are
trashed, deleted or moved out are deleted in memory_layer. It runs wherever you run it;
the memory_layer server never holds the Google token.

## Set up

1. In your own Google Cloud project, enable the Google Drive API and create an OAuth
   client of type **Desktop app**. Download its JSON. No one else's app gets access to
   your Drive.
2. Sign in once:

   ```bash
   memory-layer-gdrive auth --client-secret client_secret.json
   ```

   This opens Google's sign-in page and listens on 127.0.0.1 for its answer. The
   refresh token is saved to `~/.config/memory-layer-gdrive/token.json`, readable by you
   only. On a machine with no browser, either run `auth` on your laptop and copy the
   token file over, or run it with `--no-browser` over `ssh -L <port>:127.0.0.1:<port>`
   using the port in the printed link. (Google's device flow can't be used: it doesn't
   offer Drive read access.)
3. Record the connector and sync:

   ```bash
   export MEMORY_LAYER_API_URL=https://memory_layer.example.com MEMORY_LAYER_API_KEY=mr_...
   memory-layer-gdrive connect --user-id acme:asha --name "Support drive"
   memory-layer-gdrive sync --connector-id <id> --user-id acme:asha --folder-id <folder id>
   ```

   The folder id is the last part of the folder's Drive URL. Run `sync` on a schedule.

**The token can read your whole Drive.** Google has no scope for one folder, so
`drive.readonly` reaches every file the account can see. The connector reads only the
folder you name, but keep the token file where only you can read it, and withdraw it
when you're done.

## Options

`--no-subfolders` (read the folder itself only; fixed after the first run),
`--no-facts` (store and index files without learning facts from them), `--max-bytes`
(default 10 MiB), `--state` (where to keep the state file), `--token`.

`memory-layer-gdrive disconnect --connector-id <id> --reason "ticket 42" --forget --revoke`
stops the connector, erases everything it taught (printing the receipt), deletes the
local state file, withdraws the token at Google and deletes it. Leave out `--forget` to
keep what it taught, or `--revoke` to keep the token.

## What it does

- **Reads the folder and its subfolders.** Google Docs and Slides are exported as text;
  PDF, DOCX, HTML, Markdown and text files are uploaded as they are; anything else
  (Sheets, images, video) is skipped. The Drive file id is the document's
  `external_id`, so a changed file becomes a new version. Files are stored as external
  content, like anything from outside.
- **Reads only what changed**, from the Drive changes log. A file whose content is the
  same (same md5, or same version for Google Docs) isn't downloaded. The log position
  is saved only when a run finishes, so a run that fails is read again. Files that
  failed to download are tried again next run.
- **Deletes only what left.** A file trashed or deleted in Drive, or moved out of the
  folder, is deleted in memory_layer, which reverts what it alone taught. If the synced
  folder itself is trashed or deleted, or the account loses access to it, the run stops
  and deletes nothing: disconnect with `--forget` if you want it all gone.
- **Reports each run** to the connector as counts. Errors are printed for you and never
  sent; they name file ids, not file names.
- **Shared drives work** the same way.
- **Keeps a state file** (`~/.config/memory-layer-gdrive/state-<connector id>.json`,
  readable by you only) with ids only: folders, files, document ids, md5 and version,
  and the log position. No file names, no content.

## Google's terms

Gmail and Drive are read with Google's restricted scopes, and Google's API Services
User Data Policy (Limited Use) limits passing that data to third parties and using it
to train AI models. What this connector sends is extracted by your memory_layer server's
LLM, so pick a provider whose terms fit (production mode refuses free models). Use an
OAuth client of your own; publishing a shared one needs Google's verification. See
[Privacy for deployers](../../docs/privacy-for-deployers.md#connectors-and-google-data).

## Develop

```bash
uv run --isolated --python 3.10 --with pytest --with-editable . pytest
```

The tests never touch the network: Drive, Google sign-in and the memory_layer API are
fakes. `auth.py` is a copy of the Gmail connector's; a test fails if the shared parts
drift apart.
