# Premium Pinterest Multi-Account Engine

## Scope

This is an isolated second Pinterest system for seven new accounts. The existing Desired Plus+ account and the production `main` branch are excluded from publishing and are read only for duplicate-history seeding.

## Account-to-niche map

| Pinterest account | Niche | Board |
|---|---|---|
| ndarwinyy | Premium Technology — premium computers, AI workstations and latest upgraded technology | Premium Technology & AI Workstations |
| ahealeralchemist | Generators & Home Energy Independence | Generators & Home Energy Independence |
| phonemessage01 | Luxury Beauty | Luxury Beauty & Skincare |
| tankabdrniroula | Premium Home Entertainment, Gym & Recovery | Premium Entertainment, Gym & Recovery |
| xnext224 | Luxury Furniture & Interior Design | Luxury Furniture & Interior Design |
| creatorsearchinsightofficial | Premium Kitchen & Outdoor Living | Premium Kitchen & Outdoor Living |
| sorasongyy | Luxury Health & Comfort | Luxury Health & Comfort |

## Daily output

- 5 distinct ASINs per account per Nepal calendar day.
- Exactly 2 Pins per ASIN.
- 35 products and 70 Pins per full day across seven accounts.
- Each pair is sourced from the exact Amazon.com product page for the selected ASIN.
- Product destination is canonicalized with the `desiredplus-20` tracking tag.
- Both Pins must pass the existing post-publish destination/image verification and return distinct Pin IDs. Every Pin description includes the Amazon Associates disclosure: `As an Amazon Associate I earn from qualifying purchases.`
- No automatic retry after an ambiguous Pin-create request. The ASIN stays reserved for reconciliation.

## Duplicate protection

1. Global ASIN ledger excludes products already published by any of the seven accounts.
2. The global ledger is seeded from the existing Desired Plus+ Drive ledger, validated against its live profile and board counts. If stale, it rebuilds from read-only live board Pins and fails closed if the inventory count does not reconcile.
3. Each account has its own GitHub-backed product queue and publishing ledger.
4. Each account has an isolated local fingerprint database and a durable fingerprint history stored in its ledger.
5. Amazon image gallery candidates must be verified against the same ASIN and page title.
6. Pair-level perceptual fingerprint similarity of 0.90 or higher is rejected; near-identical historical account images at 0.985 or higher are rejected.
7. Existing AI visual-review, image-byte validation, exact-ASIN image identity and post-publish Pin verification remain active.

The similarity thresholds are automated computer-vision proxies for human-visible similarity; they are not a literal human review. Pin descriptions carry the Amazon Associates disclosure. The profile-level business names, bios and avatars are not updated by the Pinterest connector; recommended text is stored separately for manual profile setup. The pipeline is intentionally conservative and may produce fewer than five products on a day if it cannot find five products with two sufficiently distinct valid images.

## Persistence

- GitHub repository: `Ndarwin-hub/pinterest-autonomous-agent`.
- Data branch: `pinterest-multi-account-data`, separate from production `main` and the source branch.
- `multi-account-data/global_asin_ledger_v1.json`: global ASIN ownership/reservations.
- `multi-account-data/queue_<username>_v1.json`: independent account queue.
- `multi-account-data/ledger_<username>_v1.json`: independent account publishing ledger, Pin IDs, daily counts and visual fingerprints.
- The old Desired Plus+ Drive ledger is read-only and is used only to seed global duplicate history.
- Local SQLite state is isolated under each account's Kaggle working directory.

## Safety and launch

- Every Pinterest action includes an explicit Composio connection ID. No default account fallback is allowed.
- Desired Plus+ is never a publish target.
- One public niche board is created only if the target board does not exist and production mode is enabled.
- Production mode is disabled in the initial notebook preflight. All seven new accounts were observed with zero boards at the last inventory check.
- Complete profile branding (business name, bio, profile image and website/disclosure information) before enabling public publishing.
- Run one notebook instance at a time; the shared global Drive ledger does not provide a cross-run atomic lock.
- Do not claim a full daily target unless the actual verified Pin IDs and destination links are present in the ledger.
