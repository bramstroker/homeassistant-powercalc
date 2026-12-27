# Profile library consistency audits

Use this procedure for systematic audits. Start with the requested scope and the relevant entries in
[the research backlog](profile_review_todo.md). Follow its rules for pending replies and completed items.

1. Compare source profiles by manufacturer and device family using sections 2–6 of the [review procedure](../SKILL.md).
   Count model directories, symbolic links and subprofiles separately. Compare meter names and firmware across brands.
2. Separate confirmed inconsistencies from documented exceptions and questions that need more evidence.
   For each finding, give the profile path, current value, evidence and proposed correction or next check.
3. After each manufacturer, record new, reusable findings about identifiers, discovery, naming or measurements
   in the relevant section of [the model reference](model_identifiers.md). Cite the deciding sources.
   Skip entries that repeat general rules or apply only to a single correction.
4. Update the backlog for concrete unresolved questions. Specify the evidence needed to resolve each one.
   Extend `utils/library/contributor_countries.json` only with verified country evidence relevant to mains voltage.

For an audit without a PR, report findings by manufacturer and summarize cross-brand patterns.
Use the publication rules in section 8 if feedback on a PR is requested.
