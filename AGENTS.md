# Working on PatchWise

This file is about the code I like and how I like work done. It says nothing
about how PatchWise works: read the code, the README and `--help` for that.

## Code

Readability comes first. A reader should understand a function from its name
and a few lines, without having to keep the rest of the file in mind.

- **Be bold.** If a change makes the code simpler, make it, even when it touches
  many files: rename things, replace a group of arguments with one object,
  delete a layer. Don't keep an awkward shape just to make the diff smaller.
- **One name per thing.** Use the same name for the same value in config, code
  and docs, so that grep finds every use.
- **Put things where they belong.** If something is part of what a class is,
  make it a class attribute, not an argument that every caller repeats.
- **Define each value once.** Derive from what the code already has rather
  than restating it in a second place that can drift.
- **Validate once, at the boundary, and completely.** Check config and other
  input up front. After that, trust it: read values directly, with no
  `.get(..., {}) or []` chains, re-validation or defensive `try`/`except`.
- **Fail before side effects.** A run that is going to fail must fail before it
  sends mail, starts containers or writes output.
- **Fail loudly.** Don't mask a problem with `except Exception`. Catch only the
  specific exceptions you expect and can handle, and let the rest propagate.
  Use `except Exception` only when it is actually required, and log what it
  catches.
- **Keep exception handling flat.** Don't nest a `try` inside another `try`,
  `except` or `finally`. Wrap only the call that can fail. If two steps fail in
  different ways, give each its own `try` at the same level, or move one into
  its own function.
- **No compatibility shims.** When a format changes, the old one fails with a
  clear message. Don't write legacy readers or migrations unless I ask.
- **Delete what isn't needed.** That includes unused options, functions that only
  wrap a lookup, and flexibility nobody uses. Don't add options just in case.
- **Order a module by its flow.** Put code in the order things happen, each helper
  just before the code that uses it. Add new code where it fits, not at the end.
- **Keep functions small and single-purpose**, and name each one for what it
  returns or does.

## Comments and docstrings

- No huge docstrings. One line says what the function returns or does. Leave it
  out when the name already says that.
- Comment only when the reason for some code isn't clear from reading it. The
  code already shows what it does, so never comment the "what".
- Use plain words and short sentences.

## Prompt design

Write prompts that won't hold back the next generation of models: give the
goal, the context and the bar, and leave the method to the model.

- **Goal and bar, not steps.** Say what the agent has and what it must deliver.
- **Don't cap or narrow the work.** No target counts, no scope from another
  agent's guess, and tasks as open questions. Commit e1bb52d88c64 ("ai_review:
  stop scoping the reviewer to the planner's files and symbols") fixed one.
- **Reasons, not emphasis.** Explain why a rule exists. No capitals or
  repetition.
- **Say what each agent knows:** what it sees, which tools it has, and who reads
  its output.
- **Judge by evidence.** An answer stands when it cites the code. Say which way
  doubt goes.
- **Few, contrasting examples:** a bad answer, a good one, and why.
- **Show the exact output shape**, and validate the reply where required.
- **Order the system prompt:** shared, byte-identical segments first for
  cross-phase prompt caching.

## Tests

- A test pins one rule. It must not break when an unrelated default, list or
  wording changes: use stand-in data, or read the rule's own table.
- Write one test per rule, with no duplicates. Before adding a test, check
  whether one already covers the rule. When behaviour changes, update the
  existing test rather than adding another beside it.
- Never compute an expected value with the code under test.
- Tests never read or write the developer's real config.
- Check that a new test fails when its rule is broken.
- See tests/ai_code_review/test_tools.py for good examples.

## Formatting

- Run Black only on files that are Black-clean on `main`
  (`git show main:<file> | black -q --check -`). Edit any other file by hand, in
  Black's style, and leave the lines you don't change alone.

## Commits and branches

- Commit or push only when I ask.
- Commit in Linux kernel commit style.
- The subject is `area: imperative summary`, in lower case, for example
  `ai_review: configure the model of each review agent`.
- The body is plain prose, wrapped at 72 columns: what was wrong or missing,
  then what the change does.
- End with an `Assisted-by: <agent and model>` trailer, then sign off with
  `git commit -s`.
- Before pushing, rebase onto the latest upstream base.
