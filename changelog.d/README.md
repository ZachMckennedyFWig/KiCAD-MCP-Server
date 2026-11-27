# Pending changelog fragments

Each workstream writes its CHANGELOG text to its own `changelog.d/<workstream>.md` instead of
editing `CHANGELOG.md`, so that parallel branches do not conflict. The fragments are merged into the
`## [Unreleased]` section of `CHANGELOG.md` (same `### New Tools / New Features / Bug Fixes`
headings) and then deleted when the branches are merged.
