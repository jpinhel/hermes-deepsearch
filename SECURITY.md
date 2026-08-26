# Security

This skill executes no code and adds no network capability of its own — it
instructs a Hermes agent to use the web and delegation tools you already
configured. Its security posture is therefore mostly your Hermes posture.

Relevant properties:

- **Prompt injection**: fetched web content is handled as data. The child
  brief instructs subagents to ignore in-page directives; the orchestrator
  treats child-suggested sub-goals as hints filtered against the original
  question, capped at 8. This mitigates, not eliminates, injection — do not
  point deepsearch at adversarial targets with tool-approval disabled.
- **Data flow**: your questions and every fetched page go through your
  configured web backend. Run artifacts (reports, source registries) are
  written in plain text under the working directory.
- **No credentials**: the skill requires no API key of its own.

Report vulnerabilities via GitHub issues (nothing here should be sensitive
enough to need private disclosure; if you disagree, say so in the issue and
we'll take it private).
