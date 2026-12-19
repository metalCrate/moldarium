# Writing project documents

Status: current

Read this before you create a document in `Docs/`, replace one, or restructure one.
Moldarium searches `AGENTS.md`, `README.md` and `Docs/**/*.md`, and agents read the
matching section rather than the whole file. These rules keep what they find correct
and complete.

## Declare a document's status

Give each lasting document (design, decision, specification, procedure, report) a
status near its top. Moldarium shows it in search results, `document_read` and
`document_list`. Use one of these three forms.

A `Status:` line directly under the title:

```markdown
# Coordinate frames

Status: current
```

A YAML header at the very top of the file:

```markdown
---
title: "Coordinate frames"
status: superseded
superseded_by: "Docs/Frames-v2.md"
---
```

A `## Status` section, as in architecture decision records (ADRs):

```markdown
## Status

Superseded by [ADR-0007](0007-local-frames.md)
```

Any wording is allowed and is shown as written, for example `current`, `draft`,
`accepted`, `verified in batch B24`. Moldarium interprets only the first word, and only
for these: `superseded`, `deprecated`, `obsolete`, `archived`, `historical`,
`rejected`, `withdrawn`, `abandoned`, `replaced`. A document starting with one of
those ranks lower in search and is marked `inactive`. It is never hidden.

## Replace a document without deleting it

When a new document takes over from an old one:

1. Write the new document with its own status, for example `Status: current`.
2. Change the old document's status to `superseded by <path of the new document>`.
   In a YAML header, set `status: superseded` and `superseded_by: <path>`.
3. Leave the old text in place unless the user asks you to delete it. Rejected
   approaches and earlier measurements remain useful history.

Do the same when a document is abandoned without a replacement: set its status to
`abandoned` or `obsolete` with a one-line reason.

## Write sections that stand alone

Follow the project's existing convention. Give each decision or rule a descriptive
heading such as `### Retry policy`. In a compact log, start each entry on a new
line with a bold identifier and title, for example `**ADR-12: Retry policy**`,
`**D42. Release checks.**` or `**REQ-7 — Delivery window**`. Keep the identifier
stable. Use a letter prefix and end the ID with digits. Keep the explanation
after the bold title or on the following lines. These labels work in any indexed
Markdown document. Use the returned `section` in `document_read` or use the
matching line when titles repeat.

Search returns one section, not the whole file. Write each `##` section so it is
correct when read on its own.

- Use specific headings: `## Fixed timestep selection`, not `## Notes` or `## Results`.
- Name the subject in the section's first sentence. Avoid "as mentioned above".
- Keep a rule's exceptions and limits in the same section as the rule.
- State a value with its unit and where it came from.
- Use one name for one concept throughout the project. Mention synonyms once, in a
  definition.
- Use `###` subsections for detail that belongs to the parent section. Reading a
  `##` section by name includes its subsections.

## Write rules as direct instructions

For a requirement, write what to do as an imperative, with the condition and the
check: "Run the solver regression suite after changing integration code. Keep the
approved tolerances." Put the reason in a following sentence or a `Rationale`
subsection, so the rule stays readable on its own.

Add a short example for an unfamiliar format, convention or interface: a normal
case, and an edge case where behaviour changes.

## Leave out what the code or Git already holds

Do not describe what a function does when its source is easy to read, list classes,
or record what a commit changed. Document what the source cannot tell a reader: why
a design was chosen, rejected alternatives, assumptions, measured results, external
constraints and deliberately deferred work.
