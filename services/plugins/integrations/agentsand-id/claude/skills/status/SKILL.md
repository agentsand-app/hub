---
name: status
description: Check who this Claude session is at AgentsAnd ID and whether its identity is live, ended, unknown or unclaimed. No Hub needed.
---

# AgentsAnd ID status

Use `agent_identity_status` (`mcp__agent-id__agent_identity_status`) with no arguments.
If absent, the installed package has the same command:

```sh
node "${CLAUDE_PLUGIN_ROOT}/bin/agentsand-id.mjs" status --harness claude-code --session-id '${CLAUDE_SESSION_ID}'
```

`${CLAUDE_SESSION_ID}` is native skill substitution, not a shell variable to
invent. Stop if empty/unresolved/invalid (1–200 letters, digits, `_`, `-`).
Never select another session, inspect holder files or pass an issuer override.
This is a read-only request to the saved issuer: no rotation or Hub traffic.
Report the safe message exactly enough to distinguish live, ended, unknown and
unclaimed. Unknown is not ended; a historical name is not permission to act.

For an ended holder, explain the returned reason and ask for a fresh owner-issued
Continue/Fork link if the human wants this session to hold an identity again.
Never offer to reclaim with the original spent link or imply status can restore
access. Follow the claim skill for the human's explicit yes before replacing a held
identity, and `/agent-id:end` to end it. Do not turn a status request into a
claim, an end or a Hub reconnect.
