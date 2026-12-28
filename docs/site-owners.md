# For site owners

This page is for people who run a store and want Shopify Spy to stay away from it, or to read it more slowly. Shopify Spy obeys robots.txt by default, including `Crawl-delay`. It reads the group for its own product token, `shopify-spy`, whatever User-Agent its requests carry, and falls back to the `*` group when there is no `shopify-spy` group. The examples below go in the store's `/robots.txt`.

## Block it entirely

```
User-agent: shopify-spy
Disallow: /
```

The store then ends as `blocked by robots.txt` without any request beyond robots.txt itself.

## Block some paths

```
User-agent: shopify-spy
Disallow: /products.json
```

Any path prefix works the same way, such as `Disallow: /collections/`. Blocking only part of a catalog can mean more requests rather than fewer: with `/products.json` blocked, a Shopify store is read from its sitemap instead, one request per product. To stop catalog reads, block everything.

A `shopify-spy` group replaces the `*` group for this tool, as robots.txt groups do for any crawler. Repeat the `*` rules you want it to keep inside the `shopify-spy` group.

## Slow it down

```
User-agent: shopify-spy
Crawl-delay: 10
```

`Crawl-delay` works in the `shopify-spy` group or in `*`. It is applied per host as the minimum gap, in seconds, between the starts of two requests, capped at the throttle's maximum delay (60 seconds by default). It applies even when the person running the tool turns its own throttling off, but not with `--ignore-robots` (see [Limits](#limits)). `Request-rate: 1/5` (one request per 5 seconds; `1/5s`, `1/1m` and `1/1h` work too) is read the same way, as a gap of 5 seconds, and the longer of the two is used. Its time window (`1/5 0600-0845`) and `Visit-time` are ignored.

## What it does by default

Without any robots.txt rules, Shopify Spy:

- waits at least 1 second between page and API requests to a host (0.25 seconds between image downloads), and slows down further when the host's responses get slower;
- backs off on 429 (Too Many Requests), 430 and 503 responses, waits out a `Retry-After` in full, however long it is, before sending that host anything else, and speeds up again only gradually, over minutes of normal answers;
- gives up on a store that produces nothing within 30 seconds (`--bail`);
- with `--platform generic`, or when it can't tell a store's platform, follows same-site links from the store's pages, and from the homepage when there is no usable sitemap, at most 3 links deep; it skips links marked `rel="nofollow"`, and every link on a page with `<meta name="robots" content="nofollow">` or an `X-Robots-Tag: nofollow` header, and requests no URL robots.txt disallows. Links on product pages, and the homepage's once the sitemap has given products, are read only when a run would otherwise stop after 100 pages without a new product, once per store and within the same limits;
- reads a sitemap on another host only when the site's robots.txt or sitemap index names it and no sitemap on the site itself serves, and then only the URLs on the site;
- reads robots.txt once per host per run, so a change applies from the next run; when one host's robots.txt redirects to another's (`www` to the bare domain, say), that file serves both.

## Limits

robots.txt is honored unless the person running the tool passes `--ignore-robots` (`respect_robots_txt=False` in the library). That turns off its disallow rules and its `Crawl-delay` and `Request-rate` together; `Retry-After` pauses still apply, and so does the tool's default throttle (at least 1 second between page and API requests to a host) unless they also turn throttling off, which leaves no pacing but `Retry-After`. That is their choice and their responsibility, and robots.txt can't prevent it.

By default, requests carry a current browser's User-Agent rather than a fixed tool name, and the person running the tool can set any other User-Agent. A server rule that matches `shopify-spy` in the User-Agent header therefore won't match these requests, so a robots.txt `shopify-spy` group is the way to opt out. When a custom User-Agent is set, that User-Agent's robots.txt group applies as well as the `shopify-spy` group, and the more restrictive of the two wins: a URL disallowed by either is skipped, and the longer `Crawl-delay` is used. Each of the two identities falls back to the `*` group separately: with a `shopify-spy` group but none for the custom User-Agent, both the `shopify-spy` group and the `*` group apply, so a `shopify-spy` group that allows more than `*` doesn't lift the `*` rules for such a run.

A robots.txt that can't be fetched, because the host doesn't answer or answers with a 5xx, 429 or 430 error page after the retries, applies no rules for that run, as if there were none; the person running the tool is told that its rules weren't applied. A 5xx, 429 or 430 response whose body holds robots.txt rules has those rules applied.
