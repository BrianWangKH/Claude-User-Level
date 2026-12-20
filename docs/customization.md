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

All three workflows read `driver.driver_minor_fix_coverage_language` from [home defaults](../config/home.json). Despite its name, the setting selects the language for coverage, mutation and applicable red checks. It defaults to `python`. The home defines Python, Go and Rust profiles.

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
