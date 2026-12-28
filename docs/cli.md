# Command line

The CLI has two commands: `scrape`, which does the work, and `init`, which writes a config file. `spy --version` (`-V`) prints the installed version, and `spy scrape --help` (or `-h`) lists every option with its default, in the groups below. Piped, as coding agents run it, `--help` is plain unwrapped text; in a terminal it renders in panels.

## `scrape`

```bash
spy scrape [URL...] [OPTIONS]
```

Give one or more store URLs, a file of them with `--url-file`, or both: URL arguments are scraped first, then the file's. A malformed URL argument, such as `https://[bad`, is an error (exit status 2) and nothing is scraped, while a malformed line in a `--url-file` is skipped with a warning and recorded in the [status file](troubleshooting.md#the-status-file), so one bad line doesn't stop a long list. Blank arguments, such as an empty shell variable, are dropped. Results go to `./output` as JSONL unless you say otherwise; [Output](output.md) describes the files.

```bash
# Scrape a store, detecting its platform (the default)
spy scrape https://www.example.com

# Skip detection for a store you know runs on Shopify
spy scrape --platform shopify https://www.example.com

# Scrape a WooCommerce store
spy scrape --platform woocommerce https://www.example.com

# Scrape a Magento store
spy scrape --platform magento https://www.example.com

# Scrape a BigCommerce store
spy scrape --platform bigcommerce https://www.example.com

# Scrape a Squarespace store, from its product pages (one request per product)
spy scrape --platform squarespace https://www.example.com --limit 100

# Scrape a PrestaShop store, from its category listings
spy scrape --platform prestashop https://www.example.com

# Any other store, from its product pages' schema.org data (one request per product)
spy scrape --platform generic https://www.example.com --limit 100

# Several stores, from arguments or a file
spy scrape https://store1.com https://store2.com
spy scrape --url-file stores.txt

# Include collections and download images
spy scrape https://www.example.com --collections --images

# Sample 10 items into a directory of your choice
spy scrape https://www.example.com --limit 10 --output ./my-data

# Print one item to stdout and write nothing
spy scrape --peek https://www.example.com 2>/dev/null | jq '.product.title'
```

### What to scrape

- `URL...`: one or more store URLs (optional with `--url-file`).
- `--url-file, -f FILE`: a file of URLs, one per line; lines starting with `#` are comments. The file must be UTF-8 text; one that isn't, or can't be read, is an error (exit status 2).
- `--platform, -p PLATFORM`: `auto` (the default), `shopify`, `woocommerce`, `magento`, `bigcommerce`, `generic`, `squarespace`, `prestashop` or `wix`. `auto` detects each store's platform before scraping it, so one run can mix platforms. It looks for a `/products.json` products list (Shopify), then the homepage's markers, then the WooCommerce Store API and Magento's GraphQL, and behind a refused, challenged or failed homepage Wix's visitor-token endpoint too. A store with no platform detected is read as `generic`, and so is a detected BigCommerce store whose homepage exposes no Storefront API token, while one whose homepage request is blocked, refused or unanswered keeps that status. See [Auto](platforms.md#auto) and [Platform detection](troubleshooting.md#platform-detection). `shopify`, `woocommerce`, `magento` and `bigcommerce` read the platform's own API. `squarespace` reads a Squarespace store's product pages, one request per product, since its robots.txt disallows the `?format=json` collection data; with `--ignore-robots` it reads that data instead, with every variant and its stock. See [Squarespace stores](troubleshooting.md#squarespace-stores). `prestashop` pages a PrestaShop store's category listings as JSON, a page of products a request, and reads its product pages instead when no listing answers JSON; see [PrestaShop stores](troubleshooting.md#prestashop-stores). `wix` reads a Wix store's catalog through the Wix Stores storefront API, 100 products a request, or the product pages its sitemap lists when that API fails or refuses; see [Wix stores](troubleshooting.md#wix-stores). `generic` is for any other store (Shopware, a custom site): it reads the schema.org Product data (JSON-LD or microdata) on each product page a store's sitemaps list, reading first the URL shapes that have given products and emitting each product once, and follows same-site links from listed pages without a Product and, when the sitemaps give nothing, from the homepage. Once it has an item, it stops after 100 pages without a new product, after reading the homepage's and its product pages' links once when listed pages that may be products are left. It is a best-effort fallback at one request per page, so it's slow; use `--limit` for a sample, and see [Generic stores](troubleshooting.md#generic-stores). A store that fails because it looks like Shopify, WooCommerce or Magento gets a hint naming that platform, in the end-of-run summary, the [status file](troubleshooting.md#the-status-file) and the library's `StoreResult.hint` (not with `auto`, which already chose).
- `--products / --no-products`: scrape products (default: yes; Shopify only). With `auto`, it applies to the stores detected as Shopify, and a store detected as another platform is scraped for its products with a warning in the log.
- `--collections / --no-collections`: scrape collections (default: no): Shopify collections, as items of their own, or on a Wix store each product's category names (`categories`). Other platforms ignore it, likewise with `auto`.
- `--images / --no-images`: download product images into `<output>/images/full/` (default: no). Downloads from one host are at least `--image-delay` apart while throttling. See [Images](output.md#images).
- `--limit, -n INT`: stop each store after N items. The limit is per store, which is useful for sampling or testing.

### Output

- `--output, -o PATH`: the output directory (default: `./output`).
- `--name NAME`: the name before the timestamp in the run's data, status and log file names (default: the store's host with its dots as hyphens, such as `allbirds-com`, or the first host and a count of the others for several stores, such as `allbirds-com+4`). 1 to 100 of the characters `A-Z a-z 0-9 . _ + -`, starting with a letter or digit, and not a Windows device name such as `nul`. A blank value counts as unset. Set it for scheduled or multi-store runs so their files have a stable glob; see [Files](output.md#files).
- `--format, -F FORMAT`: `jsonl` (the default), `json`, `csv`, `xlsx` or `xml`. `xlsx` needs the `excel` extra; see [Excel output](output.md#excel-output).
- `--schema SCHEMA`: `native` (items as scraped, the default) or `unified` (a row per variant). CSV and XLSX are always unified. See [Schemas](output.md#schemas).
- `--peek`: print one item to stdout as JSONL and exit, creating no files or directories. With `--schema unified`, it prints that item's unified rows. Warnings, errors and the prompt for a URL go to stderr, so stdout stays valid JSONL. With `--verbose`, debug logs go to stderr too.

### Network

- `--concurrent INT`: the most requests in flight to one host at once (default: 16). While throttling, `--min-delay` spaces requests to one host, so they go out about one at a time; this caps how many can be in flight when responses are slow or with `--no-throttle`.
- `--max-stores INT`: stores scraped at once (default: 16).
- `--throttle / --no-throttle`: auto-throttle requests (default: yes). `--no-throttle` drops the adaptive delay, `--min-delay` and `--image-delay`, but a robots.txt `Crawl-delay` or `Request-rate` (unless `--ignore-robots`) and `Retry-After` pauses still apply (a 429, 430 or 503 response header, not part of robots.txt). See [Rate limiting](troubleshooting.md#rate-limiting).
- `--min-delay SECONDS`: the minimum gap between page and API requests to one host while throttling (default: 1, at most 1 request per second per host). It's a strict gap, not an average: requests go out 1 to 1.5 times the minimum apart (more if the store is slow) and never bunch up to catch up.
- `--image-delay SECONDS`: the minimum gap between image downloads from one host while throttling, the store's own host included (default: 0.25, at most 4 images per second per host).
- `--impersonate, -I BROWSER`: the browser profile each store starts with (default: `chrome`). See [Browser profiles](#browser-profiles).
- `--rotate / --no-rotate`: after a 403 or 429, retry once as another browser profile (default: yes); with `--proxy-file`, a refusal also moves the store to another proxy, and a 429 changes only the proxy. `--no-rotate` keeps one identity and proxy for the whole run. See [Retries and identities](troubleshooting.md#retries-and-identities).
- `--user-agent, -A TEXT`: send plain requests (through curl_cffi with no browser profile) with exactly this User-Agent, never switched. Can't be combined with `--impersonate`. A blank value counts as unset.
- `--proxy URL`: send every request through this proxy; see [Proxies](#proxies).
- `--proxy-file FILE`: spread the stores over the proxies in this file, one per line; see [Proxy lists](#proxy-lists). Can't be combined with `--proxy`.
- `--insecure`: don't verify TLS certificates. Otherwise they're checked against certifi's CA bundle, or against a CA of your own, such as a company proxy's: the file named by `SSL_CERT_FILE`, else `REQUESTS_CA_BUNDLE`, else `CURL_CA_BUNDLE`, and the directory named by `SSL_CERT_DIR` (hashed, as `openssl rehash` lays it out). Either one, or both together, replaces certifi's bundle rather than adding to it, so a file that should also trust public sites has to include their CAs. A file that can't be read, or a directory with no hashed certificate, stops the run before it starts, naming the variable. They are read the same way during the run, with or without a browser profile, for the store and for an `https://` proxy alike, so setting them after importing the library works.
- `--ignore-robots, -i`: ignore robots.txt: its disallow rules and its `Crawl-delay` or `Request-rate` alike. The default throttle (`--min-delay`, auto-throttling) still applies unless `--no-throttle` turns it off, `Retry-After` pauses still apply (a 429, 430 or 503 response header, not part of robots.txt), and the `generic` platform still reads robots.txt's `Sitemap:` lines. Otherwise robots.txt is matched against the `shopify-spy` token's group (else `*`), whatever User-Agent is sent; with a custom `--user-agent`, that User-Agent's group applies too, and the more restrictive of the two wins: a URL disallowed by either is skipped, and the longer `Crawl-delay` or `Request-rate` gap is used. See [For site owners](site-owners.md).

### Run control

- `--bail INT`: abort a store if it scrapes no items within N seconds (default: 30; 0 turns it off). Time spent waiting out a server's `Retry-After` doesn't count, so a rate-limited store can take much longer to fail; see [Rate limiting](troubleshooting.md#rate-limiting). Under `--platform auto`, [platform detection](troubleshooting.md#platform-detection) has its own limit of N seconds before scraping starts, not counting the waits robots.txt `Crawl-delay` or `Request-rate` puts between its requests, and scraping then gets the full N, so a slow store can take up to twice as long to give up.
- `--config, -c FILE`: a YAML config file; see [Configuration](#configuration).
- `--verbose, -v`: show debug output, logging to both the log file and the terminal.
- `--quiet, -q`: show only warnings and errors: a run that succeeds prints nothing, with no banner, settings, item counter, summary or file paths. Warnings such as a store that failed or produced no items (with its status and hints), a run with no items (with its hints and log path) or a [robots.txt that couldn't be fetched](troubleshooting.md#robotstxt-that-couldnt-be-fetched) still print. The log file still gets the details.

When a run ends, the CLI's [exit status](troubleshooting.md#exit-status) says whether any store produced items, and the [status file](troubleshooting.md#the-status-file) says how each store did.

## `init`

```bash
spy init [PATH] [--force]
```

`init` writes a default config file to `PATH` (default: `./shopify-spy.yaml`). It refuses to overwrite an existing file unless you pass `--force` (`-f`).

## `skill`

```bash
spy skill install [--global]
spy skill show
```

`skill install` copies the [agent skill](install.md#agent-skill) bundled with the installed version to `./.agents/skills/shopify-spy/` and `./.claude/skills/shopify-spy/`, or with `--global` to the same paths under the home directory, and prints each path it wrote. It replaces a previous install of the skill. When the two paths are one directory (say, `.claude/skills` is a link to `.agents/skills`), it writes the skill once and says so. When either path holds anything else, such as a file, another directory or a symlink another installer left, it names the path, writes nothing and exits with status 1; remove that path to let `spy skill install` manage it. A failure partway through also exits with status 1 and leaves the previous install in place.

`skill show` prints the skill's `SKILL.md`.

## Configuration

A YAML config file sets defaults for `scrape`, and options on the command line override it. The settings are merged first, defaults then config file then command line, and checked once: an option overrides the file's value before that value is checked, so `--limit 1` runs even when the file says `limit: 0` (and so does `--peek`, which sets the limit to 1). An invalid option value, such as `--limit 0`, is an error that names the option, with exit status 2. An invalid value in the file that no option overrides is reported as an invalid config file, with exit status 1. `--config` names the file, which must exist. Without it, the CLI reads the first of these that exists:

1. `./shopify-spy.yaml`
2. `~/.config/shopify-spy/config.yaml`

A config file looks like this, and `spy init` writes one to start from:

```yaml
# shopify-spy.yaml
scrape:
  platform: auto  # auto, shopify, woocommerce, magento, bigcommerce, generic,
                  # squarespace, prestashop, wix
  products: true      # Scrape product data (Shopify only)
  collections: false  # Shopify collections, or Wix category names on products
  images: false       # Download product images
  # limit: 100        # Stop each store after N items
  bail: 30            # Abort if no items scraped within N seconds (0 = off)

output:
  dir: ./output       # Output directory for results
  format: jsonl       # Output format: json, jsonl, csv, xlsx, xml
  # schema: unified   # native (as scraped) or unified (row per variant; csv and xlsx always)
  images_subdir: images  # Subdirectory for downloaded images
  # name: weekly-prices  # File name before the timestamp (default: the store's host)

network:
  concurrent_requests: 16  # Concurrent requests per host
  timeout: 180             # Request timeout (seconds)
  retries: 2               # Retry failed requests
  # user_agent: MyBot/1.0 (+https://example.com)  # Custom user agent (turns impersonation off)
  # proxy: http://proxy.example.com:8080  # Fixed proxy (overrides HTTPS_PROXY)
  # proxy_file: proxies.txt  # One proxy per line, spread over stores (see docs)
  # impersonate: safari  # First browser profile (default chrome)
  rotate: true             # Try another browser profile after a 403 or 429 (false = --no-rotate)
  respect_robots_txt: true
  verify_tls: true         # Verify TLS certificates (false = --insecure)
  max_concurrent_stores: 16  # Stores scraped at once

throttle:
  enabled: true            # Auto-throttle based on server response
  start_delay: 1           # Initial download delay (seconds)
  max_delay: 60            # Maximum download delay (seconds)
  min_delay: 1             # Minimum seconds between page and API requests to one host
  image_delay: 0.25        # Minimum seconds between image downloads from one host
  jitter: 0.5              # Random spread of the gaps, 0 (exact) to 1
  target_concurrency: 1.0  # Target concurrent requests (higher = faster)
```

`network.timeout`, `network.retries`, `output.images_subdir` and the `throttle` settings other than `enabled`, `min_delay` and `image_delay` (such as `jitter`) have no command-line option, so the config file is the only way to change them from the CLI. A key the file's section doesn't have, such as a misspelled `limt`, is an error that names it and the key it most resembles, and the CLI exits with status 1, as it does for a value of the wrong type. The library reads no config file; it takes the same settings as [options](library.md#options).

## Proxies

Requests honor the `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY` environment variables. To set one fixed proxy instead, use `--proxy URL`, `network.proxy` in the config file, or `proxy=` in the library; to spread the stores over several, use a [proxy list](#proxy-lists). Either one overrides those variables, `NO_PROXY` included. `http://`, `https://` and `socks5://` proxies all work out of the box.

- Credentials in the URL are masked in logs and errors (`http://USER:***@gateway:PORT`).
- `--proxy` takes credentials as typed. In the environment variables, a `/`, `?` or `#` in them must be percent-encoded (`%2F`, `%3F`, `%23`).
- To keep a password out of shell history and process lists, or out of a coding agent's transcript, set it in the environment before starting the shell or agent, or put it in a [proxy file](#proxy-lists), rather than passing it to `--proxy`.
- Through a proxy, only literal IP addresses and `localhost` names are checked against the [non-public address rule](troubleshooting.md#refused-requests-to-non-public-addresses), since the proxy resolves hostnames itself.
- A proxy changes the address stores see, not the pace: the throttle, `Crawl-delay`, `Request-rate` and `Retry-After` apply the same way through it.

A proxy's 407 (refused credentials) counts as [`no_response`](troubleshooting.md#store-statuses). A store that never answers while a proxy is in use gets a hint saying to check the proxy, or its credentials after a 407, in the CLI's end-of-run summary, the status file and `StoreResult.hint`.

### Proxy lists

`--proxy-file FILE` (`network.proxy_file` in the config file, or `network.proxies` as a YAML list) spreads a run's stores over a list of proxies. Library code passes `proxies=[...]`, or `proxies=Path("proxies.txt").read_text().splitlines()` to read the same file. It's off by default, can't be combined with a fixed proxy, and replaces the environment variables. On the command line, `--proxy` replaces the config file's list for that run, and `--proxy-file` replaces its `proxy` or `proxies`; a config file that sets more than one of the three is an error. A `~` in `network.proxy_file` is your home directory.

The file has one proxy per line. Blank lines and lines starting with `#` are skipped (a `#` later in a line is part of it, since passwords may hold one), Windows line endings are fine, and one trailing `;` is dropped from each line, as in Proxy-Seller's export. Each line takes one of these forms:

| Line | Read as |
|---|---|
| `http://user:pass@host:port`, `https://…`, `socks5://…`, `socks5h://…` | as given, credentials as `--proxy` takes them |
| `user:pass@host:port` | `http://user:pass@host:port` |
| `host:port` | `http://host:port` |
| `host:port:user:pass` | `http://user:pass@host:port`, the form of list downloads such as Webshare's |

A line counts as `host:port:user:pass` when it has no `://` and no `@` and its second field is a port, and a password holding `:` stays whole. An IPv6 host needs the URL form with brackets (`http://[2001:db8::1]:8080`). A `user:pass:host:port` line is rejected as ambiguous, and so is a file that starts with `{`, which is a provider's error response rather than a list. An error names the file and line number, never the line itself, and the run doesn't start.

Lines without a scheme are read as HTTP proxies, so a SOCKS5 port listed as `host:port` fails. From Proxy-Seller, export with `proto=https`, or keep the `socks5://` prefix its residential export writes. JSON and CSV exports aren't read; convert them to lines first, adjusting the field names or columns to your provider's:

```bash
jq -r '.[] | "\(.host):\(.port):\(.username):\(.password)"' proxies.json > proxies.txt
tail -n +2 proxies.csv | cut -d, -f1-4 | tr , : > proxies.txt  # host,port,user,pass columns
```

- **One proxy per store.** Each store keeps one proxy for its run, so its cookies, robots.txt and pacing go with one address. Stores are assigned round-robin in input order: the first store gets the first line, the second the next, wrapping around the list.
- **Gateway sessions.** Rotating gateways pin an address to a session id in the username, such as `-session-<id>` (Bright Data, Smartproxy) or `-sessid-<id>` (Oxylabs). Write `{session}` where the id goes, as in `http://user-session-{session}:pass@gate.example.com:7000`, and each store gets a random id of 8 lowercase letters and digits, so one gateway line gives every store its own address. `{session}` is allowed only in the username or password.
- **Refusals.** A 403, a 429 or a challenge page on a page or API request moves the store to the next proxy, or to a fresh session id on a `{session}` line, and the request is retried after its usual backoff. A 429 changes only the proxy, since rate limits are counted per address. A 403 or a challenge page can also be about the [browser profile](#browser-profiles), so it moves the store to another profile in the same step, and the retry differs in both address and fingerprint; with `--user-agent`, or when no profile is left, only the proxy changes. If the new proxy is refused too before it answers, the store stops switching proxies and later refusals switch only the profile, as without a list. Image downloads and `*.myshopify.com` requests never switch. `--no-rotate` turns off both switches; see [Retries and identities](troubleshooting.md#retries-and-identities).
- **Benching.** A proxy that refuses its credentials (407) or can't be reached is benched for the rest of the run, and so is one whose requests time out, fail with a SOCKS proxy error, or fail TLS through an `https://` proxy for two different stores with no answer through it in between. A request that has waited on a proxy for at least half of `--bail` when the bail gives up on its store counts as a timeout. One store's failures never bench a proxy on their own, since the store itself may be at fault. The stores on a benched proxy move to the next one without using a retry. The log has a warning naming the proxy's line and `scheme://host:port`. When every proxy is benched, the remaining stores end [`no_response`](troubleshooting.md#store-statuses) with the proxy hint.
- **Reporting.** The [status file](troubleshooting.md#the-status-file) and `StoreResult` give each store's `proxy` (the last one it used, as `scheme://host:port`), `proxy_line` (its line number in the file, counting blank and comment lines, or its 1-based place in `network.proxies`) and `proxy_changes` (how many times it switched). Switches are logged at INFO as `Switching proxy for HOST: line 1 -> line 2 (http://host:port)` or `Switching proxy session for HOST on line 1`. Credentials and session ids never appear in logs, errors or output.
- **Same pace.** A list gives stores other addresses, never a faster pace. The throttle, `Crawl-delay`, `Request-rate`, `Retry-After`, robots.txt and `--concurrent` apply per store host, whichever proxy a request takes, and `*.myshopify.com` keeps one request at a time across the run. As with `--proxy`, only literal IP addresses and `localhost` names are checked against the [non-public address rule](troubleshooting.md#refused-requests-to-non-public-addresses).

## Browser profiles

Requests go through [curl_cffi](https://github.com/lexiforest/curl_cffi) with a current browser's TLS and HTTP/2 settings and headers, the browser's own User-Agent included. Each store starts as `chrome`; after a 403 or 429 it can switch to the next of `chrome`, `safari` and `firefox`, the newest desktop profile curl_cffi has for each (see [Retries and identities](troubleshooting.md#retries-and-identities) for when it does).

```bash
spy scrape --impersonate safari https://www.example.com                # start as Safari
spy scrape --user-agent 'MyBot/1.0 (+https://example.com)' https://www.example.com  # plain requests
```

- `--impersonate BROWSER` (`network.impersonate` in the config file, `impersonate=` in the library) picks the first profile: `chrome`, `safari`, `firefox`, or any other target the installed curl_cffi accepts, such as a pinned `chrome150`. A profile outside those three comes first, followed by them. An unknown value is rejected before the run starts.
- `--user-agent TEXT` (`network.user_agent`, `user_agent=`) is the only way to send plain requests: they go through curl_cffi with no browser profile and exactly that User-Agent, never switched, so it can't be combined with `--impersonate`. Either flag replaces the other's config-file setting for that run.
- Plain requests carry that User-Agent, the same `Accept` and `Accept-Language` headers as 0.5 and earlier, and `Accept-Encoding: gzip, deflate, br` (0.5 sent `gzip, deflate`), over HTTP/1.1. The TLS handshake is curl_cffi's own, which is neither a browser's nor the same as a system curl's. They stay on HTTP/1.1, as in 0.5 and earlier, because Shopify stores answered 429 to plain HTTP/2 requests in testing.
- robots.txt and its `Crawl-delay` and `Request-rate`, throttling (`--min-delay`, `--image-delay`), `Retry-After`, `--concurrent`, `--proxy`, `--insecure` and the [non-public address check](troubleshooting.md#refused-requests-to-non-public-addresses) work the same with or without a browser profile.
