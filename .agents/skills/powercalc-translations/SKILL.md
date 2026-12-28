---
name: powercalc-translations
description: Maintain PowerCalc Home Assistant translation keys and strings across locales. Use for integration UI text, config and options flows, selectors, repairs and Crowdin translation reviews.
---

# PowerCalc translations

Use `custom_components/powercalc/translations/en.json` as the source for keys, meaning and placeholders.
Check how the affected flow, selector, repair or entity uses each string. For a review, report discrepancies
without changing files.

## Apply the change

- For new, renamed or removed keys, update English and mirror the nested key paths in every locale.
  Update affected callers and tests. Move existing translations intact for a rename that keeps the same meaning.
- For a correction to one language, change only that locale. Preserve unrelated translations, indentation
  and key order. Follow English key order when inserting keys.
- When new or changed English wording needs to be propagated, follow the user's choice. If unspecified,
  ask once before editing other locales whether to copy the English text or translate it.
  In copy mode, use the exact English text. In translation mode, match the locale's existing terminology.
- Preserve placeholder tokens such as `{entity}` and `{docs_uri}` exactly, including their order and repetitions.
  Check each locale against the English string at the same path, including any changed placeholders.
  Preserve Markdown links and formatting.

## Validate

Run both checks from the repository root.

```sh
python3 .github/scripts/validate_translations.py
uv run pytest tests/test_translations.py
```

The CI script checks for missing placeholders. The tests also compare all string paths and catch extra
placeholder names. Inspect the diff for unintended wording changes and run affected flow or repair tests
when their callers changed. Report the locales and checks covered. Distinguish structural validation
from language review.
