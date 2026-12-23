---
description: Run a gitian instrumentation pass over the current changes
allowed-tools: Bash(sh "${CLAUDE_PLUGIN_ROOT}/hooks/preload.sh":*), Bash(git:*), Bash(cat:*), Bash(head:*)
---

!`sh "${CLAUDE_PLUGIN_ROOT}/hooks/preload.sh" "${CLAUDE_SESSION_ID}" full`

`??` marks a new file, or a new folder when it ends in `/`. The last commit's files count when that
commit is part of the current work. In a repo that isn't instrumented this pass would add the first
gitian markup: go on only if the user asked for it.

Annotate the changed files above per the gitian-docs skill and the canonical spec
(`https://gitian.dev/gitian-adoption-prompt.md`). For each file, apply the duty table: update any
`@gitian` annotation whose described behavior changed, add an annotation for a newly-introduced
construct worth flagging (security-sensitive, a footgun, a real TODO, a new API endpoint), remove
annotations describing deleted code, and sync any paired `docs/<file>.md` (or `.docs/<file>.md`)
the change invalidated. If a project config was found above, respect its categories/kinds/defaults
instead of the built-in ones. Skip files with no paired doc and no annotation-worthy change —
don't manufacture coverage, and never alter runtime behavior while doing this pass.
