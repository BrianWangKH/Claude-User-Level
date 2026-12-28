# Adapt Claude-User-Level to a project

Keep reusable engineering practices in the home. Put facts that can change between repositories beside the project they describe.

| Question | Where to look |
|---|---|
| What ships by default? | [Home defaults](../config/home.json) |
| Where is a tool installed on my machine? | Local overrides in the home's config directory |
| What are the valid scopes and setup commands? | The project's CLAUDE.md |
| What checks must the project run? | Project .claude/quality-gates.json and applicable language profiles |
| What should a particular role know? | Project .claude/skills/ and its role notes |
| What belongs to one change? | The topic plan and any separate verification specification |

## Check the driver language

A repository chooses the language of its runs in its own `.claude/quality-gates.json`:

```json
{"language": "typescript"}
```

The choice applies to coverage, CRAP, mutation and the red check, in the four standalone workflows and in the Features inside an Epic. The driver reads it at the topic's base commit, so a branch cannot change its own check; a new choice counts once it is merged. A repository that chooses nothing gets `driver.driver_minor_fix_coverage_language` from [home defaults](../config/home.json), which is `python`. The driver takes that value directly from home.json, so a machine-local override does not change it.

The home has complete profiles for `python`, `go` and `typescript` (Jest, also for JavaScript). The `typescript` profile counts only in a repository that chooses it as above, for the commit gates too. Without that line, `.ts` and `.js` files are not measured, and an entry under `languages.typescript` stands alone. Install the project's packages in the main checkout: the gates copy `node_modules` from there, and a missing Jest is an error that says so. A branch must not commit its own `node_modules`: that is an error too. Packages in a directory of another name need that name in `driver.driver_package_dir_names` of the home's config. Rust has no test commands or red-check settings: see [Add a language](#add-a-language).

The settings are the home profile with the repository's `languages.<name>` entry over it, key by key. To adjust one, name it there. A recognized name alone does not establish that the commands exercise your project.

For a mixed-language change, compare the selected profile with the files under review. Check the actual test command, measured files and mutation report for each language you expect to cover. Arrange separate checks for gaps. The driver runs one language per repository, even if other gates recognize more languages.

## Add a language

The red check asks two questions: which test cases did QA change, and do they fail on the base commit? A language answers with two commands in the repository's settings. No driver change is needed. This example adds Node's own test runner.

1. Write a lister: a program that gets test files as arguments and prints their test cases. Keep it outside the test paths, where a topic can change it. `scripts/list-tests.js`:

```js
const fs = require('node:fs');

const cases = process.argv.slice(2).flatMap((file) => {
  const lines = fs.readFileSync(file, 'utf8').split('\n');
  const starts = lines.flatMap((line, at) => {
    const found = /^\s*(?:test|it)\((['"`])(.+?)\1/.exec(line);
    return found ? [{ title: found[2], first: at + 1 }] : [];
  });
  return starts.map(({ title, first }, at) => {
    const last = at + 1 < starts.length ? starts[at + 1].first - 1 : lines.length;
    return { file, title, lines: [[first, last]] };
  });
});
console.log(JSON.stringify({ cases }));
```

It prints one JSON object and exits with 0:

```json
{"cases": [{"file": "tests/a.test.js", "groups": ["sum"], "title": "adds", "lines": [[3, 5]]}]}
```

- `file`: the path as it was given.
- `title`: the name the test report uses. A part only a run knows is written `${...}` and fits any text; `%s` and `$name` do too.
- `groups` (optional): the names of the enclosing groups, outermost first, as the report has them. Two cases with the same groups and title in one file are an error once one of them is changed.
- `lines`: the first and last line of each part of the case, from 1. A changed line inside selects the case, so a table of test data belongs to it. Too many lines only select more cases. Too few miss a change.

2. Add the settings to `.claude/quality-gates.json`:

```json
{
  "language": "node-test",
  "languages": {"node-test": {
    "extensions": [".js"],
    "test": ["{node}", "--test"],
    "failed_exit_codes": [1],
    "red_check_list_command": ["{node}", "scripts/list-tests.js", "{files}"],
    "red_check_command": ["{node}", "--test", "--test-reporter=junit", "--test-reporter-destination={report}", "{file}"],
    "red_check_report": "junit",
    "red_check_assertion_pattern": "AssertionError \\[ERR_ASSERTION\\]"
  }}
}
```

| Setting | Meaning |
|---|---|
| `extensions` | The file names of the language's tests end with one of these. |
| `failed_exit_codes` | The exit codes of a run with failed tests. Any other than these and 0 is an error. |
| `red_check_list_command` | The lister. `{files}` becomes one argument for each file. |
| `red_check_command` | Runs the tests of one file and writes the report. It fills `{file}`, `{directory}` (of the file), `{names}` (the changed cases' titles, joined by a vertical bar) and `{report}`. |
| `red_check_report` | What the command writes: `junit` (JUnit XML, the enclosing `testsuite` names are the groups), `jest` (the JSON of Jest or Vitest) or `go` (`go test -json` on standard output). The `python` profile's value `pytest` names the home's own pytest check and can't be chosen for another language. |
| `red_check_assertion_pattern` | A Python regular expression that the text of a failed assertion matches. Any other failure is an error, because a broken test proves nothing. |

For TypeScript, JavaScript and Go the home needs no lister: `red_check_case_names` and `red_check_group_names` are regular expressions for the names of the calls or functions that make a test case and a group. A repository that gives `it` another name (`const itOnLinux = ...`) adds that name to `red_check_case_names`. A lister replaces both. In Go, name the function that runs a testify suite `X` `TestX`: under another name, a changed method of the suite is missing from the report.

3. Name the programs. `{node}` is a tool of `toolchains.tools` in the home's config. Add another one to `config/local.json`: `{"toolchains": {"tools": {"ruby": "ruby"}}}`. The gate sandbox hides the home directory, so a program installed there (nvm, rbenv) fails: use one installed for the whole system. Directories of installed packages go into `package_dirs`, as in the `typescript` profile.
4. Run both commands by hand on one test file, then merge the settings and the lister. The driver reads the settings at the topic's base commit, so they count from the next topic on.

Both commands run in the gate sandbox, without network, in a copy of the base commit with the topic's test files. The repository cannot loosen that sandbox. A program that is not on the machine skips the check with a warning. A command that fails, wrong output and a changed case that is missing from the report are errors that stop the run. A language with neither a lister nor a home grammar skips the check with a warning.

A test that passes on the base commit needs no more settings: the driver runs the code reviewer's mutants for it with the same two commands ([Tests that pass before the change](quality.md#tests-that-pass-before-the-change)).

This is the red check alone. Coverage, CRAP and mutation have their own keys in the same entry. The comment in the [quality-gates template](../templates/quality-gates.json) explains them.

## Give each role the facts it needs

For an HTTP client, QA notes might name the fixture that produces a raw response without a body. Developer notes might point to the shared decoder and its error contract. Reviewer notes might call out backwards compatibility for callers. Keep the public behavior in the plan so a role can check it independently.

Start from the [project skill templates](../templates/new-repo/repo/dot-claude/skills/). The hot fix worker needs both QA and developer notes. The [builder principles](../skills/principles-builder/SKILL.md) cover shared practice. [QA engineering](../skills/qa-engineering/SKILL.md) and [development engineering](../skills/dev-engineering/SKILL.md) link to detailed methods for use when relevant.

Commit project policy through the project's normal review process before relying on it. Protected checks can read policy from a committed base. Editing the candidate's settings does not establish the policy for evaluating that candidate.

## Turn a repeated instruction into a reusable convention

Suppose the last three topics each spent time finding the HTTP response fixture. Choose the narrowest place where the next person or role will need the answer.

| Observation | Good destination | Example wording |
|---|---|---|
| Only this change needs a special case | Topic plan | Preserve the existing parse error for malformed 200 responses. |
| QA keeps rebuilding the same fixture | Project QA notes | Use the raw-response fixture to exercise the decoder. The decoded fixture bypasses it. |
| Every contributor needs the same command | Project environment instructions | Document the working directory and the exact test command you ran on a clean checkout. |
| A check needs consistent enforcement | Project gate configuration | Register the command once and verify that an intentional failure reaches the gate. |
| Several repositories repeat an engineering decision | Shared skill | Explain how to choose a test boundary. Keep project fixture names in project notes. |

For a new instruction, try giving a fresh session the original task without repeating the hint. If it still has to rediscover the fixture, check which role actually loads the note before adding another copy.

## Model allocation

The default planner and hot fix worker use Opus. Spec review, code review and flow judgment use Sonnet. QA, development and verification start with Haiku. In split implementation, a role returned for repair can move to Sonnet (`driver_repair_model`) independently of its partner. A routine handoff does not imply escalation.

Set `{"driver": {"driver_repair_model": "opus"}}` in `config/local.json` to override the Claude repair model on one machine. An empty string keeps the agent model. Omitting the key uses the home default.

Epic planning uses Opus for the Epic PM and Sonnet for the Epic reviewer. A spec planner that plans a task the Epic approved runs on Sonnet (`driver_epic_spec_model`), because the Epic plan has already settled the task's scope. The investigator, a read-only role the main session dispatches to answer one question about the code, uses Haiku.

Inspect [role definitions](../agents/), [budget handling](../driver/budgets.py) and the [adapter](../driver/adapter.py) together. The run records budget inputs at startup. Changing a default mid-run is an unreliable way to change an existing run's limits.

### Set a topic budget

The planning handoff accepts optional role budgets under `plans/worker/<topic>.json` in the main checkout. For example, the following illustrative values set a default and give the reviewer its own allowance.

```json
{
  "budgets": {
    "default": 1.5,
    "code-reviewer": 2
  }
}
```

These values are in USD and feed role invocations. Do not interpret them as a cap on the combined cost of every role and retry. Leave the file out to use configured defaults. Check [budget resolution](../driver/budgets.py) before changing the project’s conventions.

### Change executors

A different CLI needs an adapter for invocation, reports and permission enforcement. Test those boundaries before entrusting it with a worktree.

## Route QA and development through OpenCode V2

Claude remains the default. For an opt-in Linux builder, install the native OpenCode V2 executable. The sandbox mounts that file alone, so a package manager shim that needs other files will fail. Use bubblewrap with user namespaces, Landlock ABI 3 or newer, system Python 3 and the built `coverage-gate` binary, which adds the seccomp filter (`python3 ~/.claude/hooks/tools/build-gates.py coverage-gate`). The driver refuses to run the builder if isolation fails.

Add the following entries to the existing `driver` object in your private `config/local.json`. Preserve unrelated settings. The runtime catalog replaces the default catalog as a unit. This example runs QA against an unauthenticated local service and sends developer work to a company gateway. Replace the paths, endpoints, model IDs and limits with values from your deployment.

```json
{
  "driver_opencode_command": "/opt/opencode/bin/opencode",
  "driver_runtime_profiles": {
    "providers": {
      "local": {
        "protocol": "openai-compatible",
        "base_url": "http://127.0.0.1:11434/v1",
        "auth": {"type": "none"}
      },
      "office": {
        "protocol": "openai-compatible",
        "base_url": "https://gateway.example.org/v1",
        "auth": {"type": "api_key", "env": "COMPANY_AI_API_KEY"}
      }
    },
    "models": {
      "coder": {
        "provider": "local", "id": "qwen3-coder:30b",
        "context_size": 32768, "max_output": 4096,
        "capabilities": {"tools": true, "reasoning": false}
      },
      "flash": {
        "provider": "office", "id": "gemini-flash", "display_name": "Office Flash",
        "context_size": 128000, "max_output": 8192,
        "capabilities": {"tools": true, "reasoning": true},
        "efforts": ["low", "medium", "high"], "default_effort": "medium"
      }
    },
    "profiles": {
      "local-builder": {"runtime": "opencode", "model": "coder", "max_rounds": 10},
      "office-builder": {"runtime": "opencode", "model": "flash", "effort": "high"}
    },
    "roles": {"qa": "local-builder", "developer": "office-builder"}
  }
}
```

Only assign models that support streaming Chat Completions, tool calls and JSON reports. The proxy appends `/chat/completions` to the base URL and requests streaming usage. An explicit profile effort overrides the model default. Include `none` only if your endpoint accepts it as `reasoning_effort`. Omit effort settings for providers that manage reasoning themselves. Verify the provider's interpretation and billing separately. Role timeouts apply, but this adapter cannot enforce a dollar cap at the gateway.

The driver reads the named environment variable and adds Bearer authentication on the host. Keep the key out of files and prompts. Use HTTPS except for unauthenticated loopback. The selected service receives project content. Enforce offline operation at the service if required.

The builder receives the project’s root `CLAUDE.md` alongside role instructions, without the global one. A reply that is not a valid report is asked for once more in the same session. It can run `ruff` when the host has it, inspect the current checkout with Git and use the installed `related-tests` and `suite-log.py` helpers. The sandbox holds a read-only copy of the Git objects reachable from HEAD, the integration target and the index, so other branches and stashes stay outside it. A private ref maps `origin/<current branch>` to the recorded integration target for test selection. The host retains control of commits. The builder sees an empty MCP configuration.

Install uv and populate the offline wheels before assigning Python tests. Each attempt uses a private uv cache and private shared memory. Tests requiring nested namespaces, network access or additional host tools must run separately in the driver’s gates. The inference proxy accepts text and client function calls only. It drops extra request options, keeps Gemini's tool-call thought signature, and rejects server-side tool declarations. A rejected request fails the role and names the field.

Each attempt starts a private server with a fresh temporary home. The driver retains only the OpenCode database for the same run, role, checkout and provider model. Repairs and CHECKPOINT continuations use the recorded session when available. The server checks that the session exists before resuming. Run cleanup removes the database. A failed launch cannot switch models.

Inference request limits are off by default. To opt in, add `"max_requests": 50` to an OpenCode profile. Choose a positive integer. Each assigned role has its own allowance per run, even when roles share a profile. Tool rounds, retries and resumed sessions consume the same allowance. The proxy reserves a request before connecting upstream, so failed connections count. Once exhausted, the driver reports the limit without forwarding another request. Omit the field to disable the limit.

A failed gate or a refused commit sends the work back to its role, and the run stops for you once the role reaches its round limit. An OpenCode profile can raise that limit for its own role with `"max_rounds": 10`. The count restarts each time implementation is entered, and these rounds do not use up the limit shared with review, mutation and merge returns. Without the field, the role keeps the shared limits.

The linked checkout appears at `/work` alongside a private temporary home and system tools under `/usr`. The Git pointer and existing plans are read-only. The common Git directory, host home and shared package caches are absent. Try a disposable topic to verify that your project can run its tests in this environment.
