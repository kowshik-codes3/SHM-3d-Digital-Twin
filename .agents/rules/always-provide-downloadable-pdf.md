---
trigger: always_on
description: Always export and provide a downloadable PDF (in both Brain artifacts and results/) for every closeout, verification, audit, or substantial report without waiting to be asked.
---

# Always Provide Downloadable PDF Rule

1. **Default PDF Export**: Whenever producing a stage closeout, round report, benchmark summary, audit, or substantial structured report, automatically render it to a clean `.pdf` (via headless Chrome `--print-to-pdf` with all plots/screenshots embedded) in both `<appDataDir>/brain/<conversation-id>/` and `results/` without waiting for the user to ask.
2. **Verify Before Linking**: Inspect the exported `.pdf` (at least confirm page rendering and embedded visuals) before citing it.
3. **Link Upfront**: Place clickable `file:///` Markdown links to the `.pdf` files at the top of the response.
