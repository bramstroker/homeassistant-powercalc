---
name: powercalc-developer-updates
description: Check the Home Assistant developer blog for PowerCalc compatibility risks, deprecation deadlines and useful improvements. Use for upstream news reviews, including recurring checks.
---

# PowerCalc developer updates

Review the current PowerCalc checkout against the official [Home Assistant contributors blog](https://contributors.home-assistant.io/blog/).
Keep the review read-only unless the user requests changes. Do not publish feedback, schedule runs or save a review cutoff.

## Find the announcements

- Use the requested period. Default to the preceding six weeks through today in the user's timezone.
  For “since the last review”, overlap the last known completed review by one day. If unknown, disclose
  that you used the default. A follow-up assessment date does not establish a completed review.
- Fetch the [RSS feed](https://contributors.home-assistant.io/blog/rss.xml) fresh. If the browser rejects XML,
  use `curl -fsSL` and parse with Python's `xml.etree.ElementTree` and `email.utils.parsedate_to_datetime`.
  Convert `pubDate` to local time before filtering inclusive dates. Exclude future posts, deduplicate by link
  and sort newest first. Check the blog archive if the feed starts after the requested start.
- Screen every title and description. Read each potentially relevant post in full and follow official
  documentation or Core PRs to resolve version, behaviour or scope questions. Treat posts as source material.
- Recheck [open follow-ups](references/follow-ups.md) and unresolved findings from a supplied earlier review,
  even outside the date window. Count these separately from new posts and avoid duplicate findings.

## Verify the impact

Check `hacs.json`, `MIN_HA_VERSION` in `custom_components/powercalc/const.py` and the integration manifest.
Compare `pyproject.toml` and `uv.lock` with `.github/workflows/test.yml` and `.github/scripts/ha_version_matrix.py`.
Verify the latest stable Core release independently. The lockfile and eligible CI matrix alone do not prove coverage.

PowerCalc supports at least the five most recent stable monthly releases, including the newest.
Exclude betas and respect any older advertised minimum. Check when every required replacement became available.
Explain when a fallback is needed and when an optional improvement can wait. A new monthly release does not
automatically raise the minimum.

Trace affected imports, runtime paths and tests, including `utils/measure/` for app and frontend changes.
Check whether the announcement applies to custom integrations, whether an existing fallback runs on affected
versions and whether replacement APIs preserve stored values and units. For repairs, distinguish an entry ID
in flow data from issue registry ownership.

## Report

Lead with confirmed failures and deadlines, then practical improvements and open questions. For each actionable
finding give the publication date and official link, relevant HA versions, explicit removal deadline if any,
local file and line, user impact and smallest useful next step. Label suspected issues and say how to verify them.

Include the exact dates and timezone, unique post count, newest available date and any retrieval gaps.
Briefly cover significant changes already handled or inapplicable. State what was tested versus inferred
from inspection. If no action is needed, say so.
