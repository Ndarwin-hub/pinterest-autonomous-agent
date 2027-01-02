# Multi-Account Daily Scheduler Plan

## Existing production schedules — preserve unchanged

The current Cloudflare Worker `desiredplus-amazon-wake-watchdog` has two verified cron triggers:

- `15 0 * * *` UTC = 06:00 Asia/Kathmandu (existing Pinterest automation)
- `25 0 * * *` UTC = 06:10 Asia/Kathmandu (existing video automation)

## New multi-account schedule — prepared, not deployed

Recommended start: `0 13 * * *` UTC = 18:45 Asia/Kathmandu.

Reason: keep the seven-account job away from the existing 06:00/06:10 NPT launches. The new job processes seven accounts sequentially, five products per account, two Pins per product, with a 300-second inter-product delay, a 30-second gap between accounts and a 3-second pause between Amazon search requests. Expected run time is approximately 2.5–3.5 hours depending on product/image validation and Pinterest API latency.

## Activation gate

Do not add the third cron trigger until all of the following are true:

1. Kaggle version 6 completes read-only profile/board preflight for all seven accounts.
2. The global ASIN ledger is successfully seeded from the current live Desired Plus+ board inventory.
3. Each profile has its branded display name, bio and profile image applied.
4. A single-account canary publishes one product with exactly two distinct verified images and correct `desiredplus-20` links; the result is reconciled in GitHub. The free Amazon search and exact gallery parser have now passed non-publishing sample tests across all seven niches.
5. A seven-account dry run confirms no cross-account ASIN overlap and each queue/ledger persists after a kernel restart.

The existing Worker currently contains only the two original cron branches. Adding the new cron before the new branch is deployed would produce a harmless unknown-schedule skip, but would not run the notebook. No schedule changes have been made.
