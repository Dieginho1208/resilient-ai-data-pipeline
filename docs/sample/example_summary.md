# Data pipeline report: mock-catalog

Run `20261201T015424Z-ed7ecb` finished with status **COMPLETED** in 0.13 s using mock (offline rules, no API key).

## At a glance

| Items in scope | Completed | Failed | Pending | Needs review | Success rate |
|---|---|---|---|---|---|
| 36 | 34 | 2 | 0 | 10 | 94% |

This run processed 24 items (22 completed, 2 failed) and made 29 HTTP requests with 0 retries.
It resumed after an unclean stop of run(s) 20261201T015420Z-5b9bf0.

## Records by category

| Category | Records |
|---|---|
| electrical | 6 |
| fasteners | 4 |
| hand_tools | 7 |
| other | 1 |
| plumbing | 5 |
| power_tools | 5 |
| safety_equipment | 6 |

## Flags that need a human

| Flag | Records |
|---|---|
| DUPLICATE_SKU | 2 |
| LOW_CONFIDENCE_CATEGORY | 2 |
| PRICE_OUTLIER | 2 |
| STALE_LISTING | 1 |
| STOCK_CONFLICT | 1 |
| MISSING_PRICE | 1 |
| SUSPICIOUS_TEXT | 1 |
| ZERO_PRICE | 1 |

## Failed items

| Locator | Reason | Attempts |
|---|---|---|
| `/product/p19-discontinued-level` | Page not found (404/410) | 1 |
| `/product/p35-mystery-fittings` | Failed validation (sku) | 1 |

## Next steps

- 2 items failed permanently (missing pages or invalid data). Fix the source, then run with --retry-failed.
- 1 prices are rendered by JavaScript. Re-run those pages with --renderer browser.
- 10 records need a quick human check. In 'Clean Data', filter Review = needs_review.
