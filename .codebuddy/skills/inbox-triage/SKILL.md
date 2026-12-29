---
name: inbox-triage
description: >-
  Use when the user drops raw notes, PDFs, screenshots, exports, or
  unstructured thoughts into 00_inbox/ or asks to process and file inbox items
  into the structured personal vault.
---

# Inbox Triage Workflow

The user should not have to manually file notes or attachments. Whenever items appear in `00_inbox/`:

## Steps

1. **Inspect** every item in `00_inbox/` (ignoring `README.md` and hidden files).
2. **Extract durable value**:
   - Read text, markdown, PDFs, or images to extract durable facts, dates, entities, decisions, and action items.
   - Check for credentials or sensitive identifiers and **never** copy raw secrets into Markdown.
3. **Route into the vault**:
   - Update existing L2 cards or create new ones following the `memory-capture` YAML frontmatter + TL;DR format.
   - Update `01_index/ENTITIES.md` and `01_index/NOW.md` when new people, assets, or open loops appear.
   - Move reference binaries/PDFs/images to `07_archive/attachments/YYYY-MM/` and link to them from the relevant L2 card.
   - For `00_inbox/proposed_updates.md`, review each proposal item with the user before applying approved changes, then archive or remove the processed proposal file.
4. **Rebuild index**: Run `python3 framework/core/vault.py reindex`.
5. **Report clearly**: Summarize what was extracted, where each item was filed, and any open questions requiring user input.
