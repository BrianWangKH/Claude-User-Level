# Adapt Claude Home to a project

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

The four standalone workflows and the Features inside an Epic read `driver.driver_minor_fix_coverage_language` from [home defaults](../config/home.json). Despite its name, the setting selects the language for coverage, mutation and applicable red checks. It defaults to `python`. The home defines Python, Go and Rust profiles.

The [driver reader](../driver/config.py) takes this value directly from home.json. A machine-local override does not change it. The [run entry](../driver/minor_fix_run.py) rejects an unknown profile. A recognized name alone does not establish that the commands exercise your project.

For a mixed-language change, compare the selected profile with the files under review. Check the actual test command, measured files and mutation report for each language you expect to cover. Arrange separate checks for gaps. The driver selects one profile here, even if other gates recognize more languages.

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

The default planner and hot fix worker use Opus. Spec review, code review and flow judgment use Sonnet. QA, development and verification start with Haiku. In split implementation, a role returned for repair can move to Sonnet independently of its partner. A routine handoff does not imply escalation.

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

Claude remains the default. For an opt-in Linux builder, install the native OpenCode V2 executable. The sandbox mounts that file alone, so a package manager shim that needs other files will fail. Use bubblewrap with user namespaces, Landlock ABI 3 or newer, system Python 3 and libseccomp.so.2. The driver refuses to run the builder if isolation fails.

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
