# Representative RANKING|LATEST item fixture (size guard)

This directory commits the exact input for the DynamoDB item-size guard tests so the size is
reproducible without `output/` (gitignored).

## Files

- `ranking-item-representative.json`: the full item object (PK=RANKING, SK=LATEST, ranked_subnets
  of 142 rows, date, last_updated).
- `ranking-item-representative-size.json`: measured size and contributions (generated).

## How it was built (2026-12-24)

1. `rankings.json` was fetched from the live CloudFront site
   (`https://dkfh19zkgqq18.cloudfront.net/data/rankings.json`) on 2026-12-24. That is the deployed
   06:00Z scoring, 143 rows including netuid 0.
2. The protocol snapshot is `output/protocol-snapshot.json` (block 9,793,581, spec 602, sha256
   a2db912ef632ab66386c22719cc6ab56352ba871cd0c83000bc420471c89b241, 143 subnets 1..143).
3. For every ranking row whose netuid exists in the snapshot (142 rows: 1..142; netuid 0 is not a
   subnet in the snapshot) add `emission_weights`, `credited_flow`, `emission_gate_info`
   (null for 109/138/142/143) and the snapshot `gate_state` object, exactly as the Finalizer
   `_generate_rankings` copies them. The other ranking fields are the live ones.
4. `date` = `2026-12-24`; `last_updated` = `2026-12-24T16:00:00+00:00` (fixed strings, not used in
   the size calculation beyond their own bytes).

## Measured size (AWS accounting; the first draft's numbers are superseded)

AWS CapacityUnitCalculations: string = UTF-8 bytes; number = ceil(significant digits/2)+1; boolean
or null = 1; a List or Map = attribute name bytes + 3 bytes for the container once + 1 byte per
element + nested element sizes (map keys included). The container overhead is NOT 3 bytes per
entry. Number digit count = len(Decimal(str(v)).normalize().as_tuple().digits): zero is ONE
significant digit, so its size is ceil(1/2)+1 = 2, not 1. (Revision 2 wrongly special-cased zero
to 1 and got 328,743; the reproducible value is 330,902.) The four field buckets include their
1-byte per-map-element overhead and sum with base to exactly 330,902.

- `dynamodb_item_size(item)` = 330,902 bytes (323.1 KiB) for the 142 rows
- vs 409,600 hard limit: 78,698 bytes headroom; vs 368,640 soft limit: 37,738 bytes headroom
- contributions: gate_state copies 101,672 B (99.3 KiB), emission_weights 61,209 (59.8 KiB),
  emission_gate_info 53,521 (52.3 KiB), credited_flow 30,285 (29.6 KiB), base without protocol
  blobs 84,215 (82.2 KiB)
- The earlier 335.5 KB (review) and 347.4 KB (first draft) came from a formula that added 3 bytes
  per map entry and are NOT the AWS accounting. They are superseded by this fixture.
- 143-row counts are not available without inventing a missing row; 142 is the reproducible
  committed sample. Any new ranking field must keep this fixture below the 368,640 soft limit.

## Reproduce

Compute `dynamodb_item_size` with the formula above on the loaded JSON. JSON file size/whitespace
does not matter; the DynamoDB number is the relevant one.
