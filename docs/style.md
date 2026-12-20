# Documentation Style Guide

This page defines the writing conventions for Huginn documentation. Follow these rules when creating or editing pages under `docs/` and `README.md`.

## Structural rules

### Use headings for structural divisions, not bold text

If a piece of text introduces a distinct concept, variant, or category that a reader might want to jump to, make it a heading (`###`, `####`), not bold inline text. Headings appear in the table of contents, enable deep linking, and help readers scan the page.

Avoid bold inline labels as pseudo-headings:

```markdown
**Leaf groups** (groups that directly list test IDs): the test ID is removed.

**Composite groups** (groups that inherit via `groups`): the test ID is added to `exclude_tests`.
```

Use proper Markdown headings instead:

```markdown
#### Leaf groups

Groups that directly list test IDs in `tests` have the test ID removed from the list.

#### Composite groups

Groups that inherit from other groups via `groups` have the test ID added to `exclude_tests`.
```

### No bare numbered headings

Do not prefix headings with bare numbers (`### 1. ...`) to indicate sequence. Headings should describe content rather than position, since page layout already conveys order.

Avoid bare numbered headings for sequences or steps:

```markdown
### 1. Run in learning mode
### 2. Preview changes
### 3. Apply the prune
```

Use descriptive headings instead (and use a numbered list inside a section when explicit step order matters):

```markdown
### Run in learning mode
### Preview changes
### Apply the prune
```

Explicitly named reference labels such as `## Rule 1: ...` are acceptable when items are cross-referenced by number elsewhere in the documentation.

### Heading hierarchy

Use heading levels to reflect the document outline, and never skip levels (for example, `##` followed directly by `####` with no `###` in between):

- `#` is reserved for the page title (one per page).
- `##` marks major sections.
- `###` marks subsections.
- `####` marks sub-subsections and should be used sparingly.

### Frame lists and avoid bold-dash list items

Introduce bulleted or numbered lists with a brief framing sentence rather than dropping a bare wall of bullets directly under a heading.

Avoid the `**Label** - explanation` list pattern (whether separated by a hyphen or an em-dash). When a list item needs a highlighted takeaway, make the bold portion a complete sentence ending in a period, followed by the unbolded explanation.

Avoid bold label fragments followed by a dash:

```markdown
- **Bold-as-heading** - If bold text introduces a topic, make it a heading.
```

Use a complete bold sentence ending in a period instead:

```markdown
- **Use headings instead of bold text.** If bold text introduces a topic, promote it to a real heading.
```

## Tables

### Pad table cells for alignment

Markdown tables must have cell contents padded so that column borders align vertically, keeping tables readable in plain-text editors and git diffs.

Unpadded table (avoid):

```markdown
| Option | Default | Description |
|--------|---------|-------------|
| `--plan` | (required) | Path to test plan. |
| `--dry-run` | off | Preview changes. |
```

Padded table (preferred):

```markdown
| Option      | Default    | Description        |
| ----------- | ---------- | ------------------ |
| `--plan`    | (required) | Path to test plan. |
| `--dry-run` | off        | Preview changes.   |
```

Use `mdformat` with the `mdformat-gfm` plugin to fix table formatting automatically:

```bash
uv run --group docs -- mdformat docs/
```

To check without modifying files (suitable for CI):

```bash
uv run --group docs -- mdformat --check docs/
```

Both tools are declared in the `docs` dependency group in `pyproject.toml`.

### Collapse large raw tables

When presenting dense benchmark or reference data, lead with a compact summary table and key takeaways, and place bulky raw tables inside an expandable `??? info "..."` admonition block.

## Punctuation and typography

### No em-dashes or double-dashes

Do not use the Unicode em-dash character (U+2014) or double hyphens (`--`) in prose. Prefer commas, parentheses, colons, or separate sentences. When a dash break is genuinely needed, use a single space-surrounded ASCII hyphen (`-`).

Avoid double hyphens or em-dashes:

```text
The command reads results -- then modifies the plan.
```

Use normal punctuation or a single space-surrounded hyphen instead:

```text
The command reads results and then modifies the plan.
```

### No smart quotes

Use straight ASCII quotes (`"` and `'`), not curly or smart quotes. Make sure your editor does not auto-replace straight quotes in Markdown files.

### Use Oxford commas

Follow American English conventions and use the Oxford comma consistently in lists of three or more items (for example, `plan, testbed, and targets`).

## Prose style

### Lead with the outcome, not the mechanism

When explaining what a feature does, state the user-visible outcome first, then explain the internal mechanism if needed.

Mechanism-first (avoid):

```text
The framework iterates context.targets and checks each device against the returned devices dict, marking absent ones as NOT_APPLICABLE, which means the device is excluded from the test.
```

Outcome-first (preferred):

```text
Devices with no applicable data are excluded from the test. The framework detects this by comparing the targets list against the devices returned by gather_state.
```

### Avoid LLM writing patterns

When drafting or editing documentation with AI tools, watch for and remove these common patterns:

- **Bold-as-heading.** Covered above; if bold text introduces a topic, promote it to a real heading.
- **Clipped contrastive punchlines.** Avoid staccato pairs such as *"Groups simplify targeting. They do not change execution order."* Write natural, complete explanations instead.
- **Formulaic rationale templates.** Avoid repeating the same `"We considered X..."` or `"The drawback is..."` framing across every section, as well as filler labels like `"What this shows:"`.
- **Redundant lead-in sentences.** Phrases such as *"Let's take a look at..."* or *"In this section, we will explore..."* add no information. Start directly with the content.
- **Over-qualification.** Phrases like *"It is important to note that"* or *"It should be noted that"* can almost always be deleted without changing meaning.
- **Trailing summaries.** Avoid restating what was just explained in an *"In summary"* paragraph at the end of a well-structured section.

### Hedge opinionated statements and stay focused

State experience-based design preferences honestly (for example, *"In our experience in network automation..."*) rather than presenting opinions as universal absolutes.

Avoid name-dropping or comparing against external libraries and tools inside general rules or guides. Keep ecosystem comparisons confined to dedicated comparison sections.

### Document intended behavior

Write documentation for the framework's intended behavior and durable conventions rather than transient work-in-progress state. Avoid baking short-lived pilot lists, draft banners, hardcoded counts, or unfixed code bugs into documentation where they can quickly go stale; track implementation gaps in issues instead.

## Code examples

### Use fenced code blocks with language tags

Always specify a language tag (`yaml`, `python`, `bash`, `text`, `json`) on fenced code blocks for proper syntax highlighting.

```yaml
test_cases:
  "1.0.0":
    title: Verify Hostname
    job: catalog.iosxe.version.verify_hostname
```

### Separate competing examples into distinct code blocks

When comparing two approaches (such as preferred vs. avoided, or before vs. after), place each example in its own code block with a brief sentence of prose before each explaining the difference. Do not pack competing snippets into a single code block separated only by inline comments.

### Show realistic inputs and outputs

Code examples should use plausible values (real command names, realistic IP addresses, and device names that match the documentation context) instead of placeholder patterns like `foo`, `bar`, or `example-1`. Show concrete outputs alongside inputs whenever illustrating behavior rather than only describing them in prose.

Verify all code snippets and commands against the codebase. When an example uses a simplified configuration to focus on a concept, state that explicitly.

## Cross-references

Link to other documentation pages using relative paths, and include a brief description of what the linked page covers so readers can decide whether to follow it.

Unhelpful link text (avoid):

```markdown
See [here](reference/test-plan.md).
```

Descriptive link text (preferred):

```markdown
See [Test Plan Schema - Targeting](reference/test-plan.md#targeting) for the full target block schema.
```

## Terminology

Use Huginn's defined vocabulary consistently across all pages:

- **Follow the glossary.** Use the canonical terms defined in [Glossary](concepts/glossary.md) consistently across user guides, design docs, and reference pages.
- **Use standard Python terms and plain English.** Write *"subclass of"* instead of *"is a kind of"*, and prefer concrete wording over vague jargon.
