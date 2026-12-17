# memory-layer-web

Reads chosen web pages into [memory_layer](../../README.md): a same-site crawler that
uploads what changed, deletes what the site says is gone, and reports each run.
Pages are fetched from wherever you run this, never by the memory_layer server.

## Use

```bash
export MEMORY_LAYER_API_URL=https://memory_layer.example.com MEMORY_LAYER_API_KEY=mr_...
memory-layer-web connect --user-id acme:asha --name "Help centre"
memory-layer-web sync --connector-id <id> --user-id acme:asha --seed https://help.acme.com/
```

Run `sync` on a schedule. Options: `--max-depth` (links from a seed, default 2),
`--max-pages` (per run, default 100), `--delay` (seconds between requests to a host,
default 1, or the site's `Crawl-delay` if longer), `--allow-host` (another host to
follow, by exact name; repeatable), `--no-facts` (store and index pages without learning
facts from them), `--state` (where to keep the state file).

`memory-layer-web disconnect --connector-id <id> --reason "ticket 42" --forget` stops the
connector and erases everything it taught, printing the receipt; it also deletes the
local state file. Without `--forget` the connector stops and what it taught stays.

## What it does

- **Crawls the seeds' own hosts only**, breadth first, within the depth and page limits.
  A subdomain or another site is followed only if you name it with `--allow-host`.
- **Obeys robots.txt** (user agent `memory-layer-web`), `rel="nofollow"` links and
  `<meta name="robots">` (`noindex` pages are read for links but not uploaded). A
  missing robots.txt allows everything; a 401, 403, server error or failure to fetch it
  stops the crawl of that site for the run.
- **Uploads what changed.** Pages are fetched with a conditional GET; a `304` sends
  nothing. A changed page is uploaded as fetched (HTML, PDF, DOCX, Markdown or text)
  with its canonical URL as `external_id`, so memory_layer keeps one document per page and
  a new version when it changes.
- **Deletes only what is gone.** A page answering `404` or `410`, during the crawl or
  when a remembered page is checked again, is deleted in memory_layer, which reverts what
  it alone taught. A page that simply wasn't reached this run is left alone.
- **Reports each run** to the connector as counts (`added`, `updated`, `deleted`,
  `skipped`, `failed`). Errors are printed for you and never sent.
- **Keeps a state file** (`~/.config/memory-layer-web/state-<connector id>.json`, readable
  by you only) with each page's document id, `ETag` and `Last-Modified`: no page content.

## Guards against server-side request forgery

A page, a redirect or a link can point anywhere, including inside your network. Before
connecting, every address a host name resolves to must be public: private, loopback,
link-local, multicast, reserved and unspecified addresses are refused, and so are cloud
metadata endpoints (`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`, ...).
The check runs where the connection is made, and the connection goes to the address that
was checked, so a DNS answer that changes in between (DNS rebinding) can't slip past it.
Only `http` and `https` are fetched; redirects are checked hop by hop (at most 5, and
not off the page's host); bodies stop at 10 MiB; only the types memory_layer reads are
kept; requests time out after 10 seconds. Proxy settings in the environment are
ignored. With `--proxy`, the proxy decides where requests go and the checks apply to the
proxy alone.

## Your right to store pages

The connector stores the text of every page it fetches in your memory_layer server.
Crawl only sites you may copy and keep, and respect their terms. See
[Privacy for deployers](../../docs/privacy-for-deployers.md).

## Develop

```bash
uv run --isolated --python 3.10 --with pytest --with-editable . pytest
```

The tests never touch the network: sites, DNS and the memory_layer API are fakes.
