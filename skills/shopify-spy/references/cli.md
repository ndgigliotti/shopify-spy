# CLI recipes

The commands below use `spy`; without an install, write `uvx shopify-spy`
in its place. `spy scrape --help` is plain text when piped and lists every
option with its default.

## Recipes

```bash
# One item, to learn the shape (stdout only; stderr has the warnings)
spy scrape --peek https://www.example.com 2>/dev/null | jq .

# The same item as unified rows, one per variant
spy scrape --peek --schema unified https://www.example.com 2>/dev/null

# A sample of 20 items per store into ./output/data/
spy scrape --limit 20 https://www.example.com

# A whole catalog as CSV (always one row per variant)
spy scrape --format csv https://www.example.com

# Native items as JSONL into a directory of your choice
spy scrape --output ./runs/example https://www.example.com

# Unified rows as JSONL, from several stores
spy scrape --schema unified https://store1.example https://store2.example

# Many stores from a file (one URL per line, # starts a comment)
spy scrape --url-file stores.txt --format csv

# Product images too, into <output>/images/full/
spy scrape --images https://www.example.com

# Shopify collections as well as products
spy scrape --platform shopify --collections https://www.example.com

# A Wix store, with each product's category names
spy scrape --platform wix --collections https://www.example.com

# A store whose platform you know: skip detection
spy scrape --platform woocommerce https://www.example.com

# Any other store, from its product pages (listed in its sitemaps, or found by
# following links): one request per product, so sample
spy scrape --platform generic --limit 50 https://www.example.com
```

Add `--quiet` when you only need the files: a successful run then prints
nothing, and warnings and failed stores still print. `--format xlsx` needs the
`excel` extra (`uvx --from 'shopify-spy[excel]' spy ...`).

## Where output lands

```
<output>/                  ./output unless --output says otherwise
  data/<host>_<UTC timestamp>.jsonl   the items (or .csv, .json, .xml, .xlsx)
  status/<same name>_status.json      how each store did
  images/full/<sha1>.<ext>             only with --images
```

Each run writes new timestamped files; nothing is overwritten. The name starts
with the store's host, dots as hyphens (`allbirds-com_…`), or the first host and
a count of the others for several stores (`allbirds-com+4_…`), or `--name NAME`
(`output.name` in the config file). Scheduled or multi-store runs should set
`--name` for a stable glob such as `weekly_*.jsonl`. Names sort by host, not
time, and don't carry the platform, so a run that needs files of one platform or
shape sets `--name` (`--platform shopify --name shopify-weekly`); the `platform`
field tells items apart only once they are read. At the end of a run the CLI
prints the exact paths as `Data: ...`, `Status: ...` and `Log: ...` lines;
use those rather than globbing. `--peek` writes none of these.

## Read the status file

The status file is JSON, written for every run except `--peek`, with one entry
per URL:

```bash
status=output/status/allbirds-com_2024-01-15T10-30-00+00-00_status.json

# Every store's outcome
jq '.urls[] | {url, items, code, platform, detection, hint}' "$status"

# Only the stores that need attention
jq '.urls[] | select(.code != "ok") | {url, code, hint, suggested_platform}' "$status"

# Where the data and log files are
jq '{data_file, log_file, items_written, finish_reason}' "$status"
```

`code` is the machine value to branch on (one of the codes in
[failures.md](failures.md)); `status` is the human label. `hint` says what to
try for that store, and `suggested_platform` names the platform a store looks
like when the one used seems wrong, or `generic` when the platform is right but
its catalog API can't read the store (a BigCommerce Catalyst storefront run with
`--platform bigcommerce`, or a Wix site without the Wix Stores app). The log file
has the details.

## Exit status

Branch on the exit status only to tell "some store produced items" from "none
did" or "the command was wrong"; then read the status file for each store. The
codes are listed under
[Exit status](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/troubleshooting.md#exit-status).

## Config files

`spy init` writes `./shopify-spy.yaml`, which later runs in that directory read
by default; options on the command line override it. A config file left in the
working directory changes every run there, so check for one when results look
odd. See
[Configuration](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/cli.md#configuration).

More: `spy scrape --help`,
[Command line](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/cli.md)
and [Output](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/output.md#files).
