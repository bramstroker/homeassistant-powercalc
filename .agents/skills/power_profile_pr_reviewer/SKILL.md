---
name: power-profile-pr-reviewer
description: Review Powercalc PRs under `profile_library/` for model identity, discovery compatibility, metadata, measurement quality and calculation strategy. Also use for profile library consistency audits.
---

# Powercalc profile review

## 1. Scope the review

For a **library consistency audit**, follow [the audit procedure](references/library_audit.md).
For a **PR review**, leave the research backlog and manufacturer notes untouched. Identify the base and head
commits and read the diff, device information, relevant discussion and affected profiles.

Review changes in context, including affected links, subprofiles and adjacent models. Focus feedback on problems the
change introduces or exposes. Separate required fixes from optional improvements and assume good faith.

## 2. Check structure and run validation

Check `profile_library/<manufacturer>/manufacturer.json` and `profile_library/<manufacturer>/<model>/model.json`.
Keep measurements and related files with the correct model or variant. Never edit the generated `library.json` manually.

Run the relevant checks from the repository root with the proposed profile files in place. For external PRs, use
the trusted base checkout with those files overlaid in a temporary worktree, or inspect the corresponding CI results.

```sh
uv run --locked --only-group library --no-build python -m utils.library.validate_model_json
python -m utils.library.validate_lut_files profile_library
python -m utils.library.scan_lut_quality profile_library --severity error --fail-on-issues
```

- Use `manufacturer_schema.json` and `model_schema.json` as the source of truth for required fields and types.
  Check that `created_at` represents a real UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format.
- A subprofile inherits omitted fields. Use `sub_profile_schema` in `utils/library/validate_model_json.py`
  for its overrides. Check the effective profile separately. A subprofile can explicitly set standby to zero.
- For `linked_profile`, resolve the exact target path. The loader applies the target's fields over the referring
  profile and loads variants from the target directory. Check for broken links, cycles and conflicting strategies.
  When available, compare the effective configuration with a freshly generated index preview.

## 3. Check identity, discovery and migration

For new profiles, renames and changes to identifiers or product claims, consult
[the model reference](references/model_identifiers.md) selectively. Read **Decision rule**, **Universal exclusions**,
the relevant manufacturer table row and its detailed section. Search for the brand, aliases and model code to find
related brands and primary sources. Skip unrelated sections.

- **Directory** — use the stable, specific code for the measured hardware, for example `ikea/LED2401G5`.
  Verify it against the label, technical documentation or official API. Compare the integration's Home Assistant
  `manufacturer`, `model` and `model_id` fields. A generated PR value or familiar code pattern alone is insufficient.
- **Display name** — use a concise product description without repeating the manufacturer or merely echoing the ID.
  If the official name matches the ID, use a verified category such as `Smart Plug`. Preserve distinctions
  such as fitting, size and generation.
- **New aliases** — require evidence that the integration reports the exact value for this hardware. A raw protocol
  signature alone cannot establish a manufacturer alias. Check IDs and aliases case-insensitively across all matching
  manufacturers. Accept shared discovery values only where the reference documents safe candidate selection.
- **Released aliases** — compare the affected lookups with released `library.json` history. Keep each distinct
  published manufacturer and model alias verbatim, including old spellings. Add verified corrections alongside it.
  Deduplicate identical entries only if the exact value remains. Report a confirmed wrong-device match with
  evidence and request a compatibility decision before proposing removal or reassignment.
- **Renames and consolidations** — use `legacy_ids` only for former directory IDs. Include each one to migrate
  saved selections. Keep an old ID in `aliases` when it also serves discovery. Update inbound links and move all
  associated files. Verify old selections and current discovery separately. A documented manufacturer migration
  may rely on aliases alone if both old values are preserved as exact aliases and the full pair resolves uniquely
  across every matching brand.

Apply explicit manufacturer exceptions only within their documented scope, such as Amazon DSN discovery aliases.
They do not override the schema or the protection of released aliases. If sources conflict, say which label,
integration diagnostics or revision evidence would resolve the question. Never guess a replacement.

## 4. Verify product metadata

Check claims against the exact product, region and hardware revision. Leave unsupported optional fields unset.

- Use `compatible_integrations` for discovery restrictions. The obsolete root `integration` key is ignored.
- `device_specs.rated_power` records manufacturer input or own consumption. Keep measured `max_power`, adapter
  output capacity and maximum switchable load separate.
- `mains_voltage` records the nominal AC supply during measurement. Prefer the PR or `voltage_range`. Otherwise
  require agreement between verified contributor country, regional product variant and meter. Consult
  `utils/library/contributor_countries.json`. A fitting alone is insufficient. Omit for ambiguous regions or
  measurements downstream of a low-voltage supply.
- `device_specs.connectivity` lists protocols the device uses in operation. Check both sides of a gateway and pair
  Matter with its verified transport. Exclude phone-only commissioning radios and assumptions based on integration.
- `gtin` is an array of verified retail EAN-8, UPC-12, EAN-13 or GTIN-14 strings. Include packs containing only the exact
  model. Exclude mixed bundles and other revisions. A valid checksum cannot turn a SKU or 12NC into a barcode.
  Retain a barcode separately as an alias when required for discovery.
- `product_url` should be a stable HTTPS manufacturer or brand-owner page for the measured variant. Prefer
  a consistent English or language-neutral storefront when the regional variant matches. Remove tracking and
  unnecessary selectors. Keep a required parameter only for a documented canonical route such as Müller Licht.
  Prefer the exact product page. If unavailable, accept an archive, support or family page listing the variant.
  Exclude generic resolvers, search or category pages, third-party sellers, PDFs and electrically different successors.

## 5. Check meter and firmware names

For new profiles, new measurements and changes to either field, check `measure_device` and `measure_device_firmware`,
including explicit subprofile overrides. Compare source profiles across all brands. The generated index can lag
behind. Run both commands on the audited revision. For PRs, use the clean base revision as the baseline and
compare new entries within the PR with each other too.

```sh
python -m utils.library.field_counts measure_device
python -m utils.library.field_counts measure_device_firmware
```

From a PR checkout, set `base` to the PR base commit SHA and use this alternative without switching branches.

```sh
git grep -h -E '^[[:space:]]*"measure_device(_firmware)?"[[:space:]]*:' "$base" -- 'profile_library/**/model.json' | sort | uniq -c | sort -nr
```

- Check that the meter is identifiable. Question empty values, generic labels like `Shelly 3` or a copied product
  name. A second identical plug or documented self-metering can be valid. Accept `N/A`, `See linked profile`
  or `From manufacturer specifications` only when the measurement source justifies it.
- Search by model code, case, spacing, punctuation and brand prefix. Similarity and frequency are clues.
  For confirmed matches, suggest the exact established spelling inline, e.g. `Shelly Plus1PM` → `Shelly Plus 1PM`
  or `Tapo P110M` → `TP-Link Tapo P110M`. Accept new verified meters under their brand and model.
- Preserve generation and regional distinctions. `Shelly PM Mini Gen3` and `Shelly 1PM Mini Gen3` are different.
  Ask for the meter label or measurement settings when uncertain.
- Keep firmware in its own field. Use `ESPHome` and `Tasmota` casing and preserve versions and build identifiers.
  Retain each meter name for multi-meter setups. Put quantities, roles and conditions in `measure_description`.

## 6. Check measurements and calculation strategy

Compare the effective profile with similar devices. Investigate implausible standby, rounded readings, unexplained
reuse or inconsistent power ranges. Ask for the missing measurement details and never invent values.
For grouped lights, check the tool version and `NUM_LIGHTS`. The light runner divides readings, including standby,
by the configured count. Do not divide per-light values again.

- **Fixed and state-based** — check realistic state values, standby and coverage of relevant states. For
  `multi_switch` check combinations and increments. Check each `composite` branch and its conditions.
- **Battery rate** — check the battery level source and charging energy in Wh per percentage point.
- **Linear** — verify endpoints and calibration for inverted ranges or implausible curves. A non-metering
  `smart_dimmer` may supply only standby values when the user sets load limits during setup.
- **LUT** — verify tables exist for the required modes in the effective model or applicable variants. The validator
  scans existing files and can miss an empty model directory. Check coverage, duplicate rows, spikes and outliers.
  New contributions use plain `.csv` per the PR template. Accept existing `.csv.gz` files. If a change introduces
  both forms, compare decompressed data and keep one plain CSV when equivalent. Investigate divergent copies.
- **Own consumption** — reserve `only_self_usage: true` for metering `smart_switch`, `smart_dimmer` and
  `power_meter` profiles. Verify the exact model's metering capability and flag a likely omission when a metering
  plug or dimmer supplies only `standby_power` and `standby_power_on`. Never use sensor naming overrides at the root or in
  `sensor_config`. The integration handles device power and energy naming.

## 7. Prepare the review

Give a **verdict** (Approve, Approve with nits, or Request changes) and **key findings**. Include a
**suggested reviewer comment** when needed. Cite affected files, evidence, impact and the smallest actionable fix.
State which checks ran and any limits. Keep questions, directory renames and uncertain changes in the review body.

For fixes the author can apply directly, prepare inline GitHub comments with fenced `suggestion` blocks.

- Target the smallest relevant line range on the new side of the current diff. Include the complete replacement,
  preserving indentation, commas and unrelated fields.
- Keep independent suggestions separate and non-overlapping. Group dependent edits where possible.
  Validate the resulting JSON against the applicable schema with each suggestion separately and all together.

## 8. Obtain approval and publish

Show the target PR, complete review body and each proposed file, line range and exact suggestion. Ask whether to
publish and wait for approval of that text and target or an explicitly identified batch. A request to review,
continue or draft feedback does not authorize posting. Once approved, publish unchanged feedback without asking again.

Before posting, recheck the head diff and latest discussion. Skip resolved or duplicate requests. If the proposed
text or target must change, show the revised draft for approval. Submit approved inline suggestions together in one
review against the reviewed commit and verify the posted body and line placements.

When published feedback requires information or changes from the author, add the existing `waiting-for-author`
label, preserve all other labels and verify the result. Drafts, approvals and optional suggestions requiring no
reply do not trigger this label.
