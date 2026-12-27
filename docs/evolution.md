# How Claude-User-Level evolved

I started with Claude Code settings. Before asking an agent to do more work, I wanted to understand which files it could touch. Several lines of development grew out of that question and overlapped in time.

## From blocking commands to controlling changes

I tried to list Git operations an agent should never perform. Each new way to express an operation made the list harder to trust. Protecting Git metadata with read-only access and handling selected actions through PreToolUse made the protected resource easier to reason about.

Hooks could run outside the agent's sandbox. That gave me a place to record facts the agent should not be able to rewrite. A hook invocation ends after one event. A protected state directory lets the next invocation check what happened earlier.

Then I started using hooks to require tests. A trusted hook launching an agent-written test could hand its own privileges straight back to generated code. That is why the execution boundary around a test matters separately from the boundary around the agent that wrote it.

## From subagents to a graph

I wanted sibling worktrees with a layout and lifecycle I could control. Native Git worktrees gave each topic its own checkout. Initially I delegated to subagents. Later I ran a headless Claude process in each worktree.

### First, shrink the coordinator's context

At one point the most expensive agent was the one coordinating everyone else. The simplest change was to run `/compact` automatically at settled handoffs. Once QA had committed the tests, the coordinator could focus on development. The development commit was another natural boundary. A final compaction at the end of the run kept the session small in case a plan change meant reopening it.

The coordinator kept the topic, branch, completed phase, next step, commit IDs, agent IDs and open decisions. It could drop long reports, tool output and file contents. The next phase could recover the details from the plan, Git and the files themselves.

### Then ask why the coordinator was there

Compaction addressed how much the coordinator had to read. I still paid for a model call to decide what to do after a successful check, even when the workflow prescribed exactly one next step.

I asked Claude to examine earlier sessions and explain why the coordinator's context grew so large. It was mostly reading one subagent's output and sending it almost verbatim to the next. The same text cost tokens on the way in and again on the way out, then stayed in the conversation. Most other calls simply followed the feature-flow skill's prescribed steps.

Claude estimated that less than 5% of the coordination required judgment. That was a rough assessment of those sessions. It says nothing about the reasoning needed to design a test or diagnose a bug.

### Why LangGraph

I finished a first version of the workflow in scripts. It still had a few bugs, and the sequence was hard-coded. While planning the next round of fixes, I was also looking at how fragile the hook tests had become. Changing a workflow meant reasoning about the events Claude Code emitted and recreating their environment in tests.

I wanted to reuse a decision or a whole sequence without tying it to a particular CLI event. LangGraph let me put individual operations in nodes and share a subgraph where multiple workflows needed the same guarantees. Minor fixes and features now share implementation and repair logic while keeping different review policies.

The separation also gives another executor, such as Codex, a possible starting point. Claude Code still supplies the shipped role adapter and interactive hooks. Supporting another CLI would require its own invocation, report handling and permission checks. [See the current boundary](../ARCHITECTURE.md#driver-and-role-nodes).

### Keep a judge for the remaining decisions

A review can identify a real issue without establishing whether it belongs in this change. Deferring it might violate the agreed behavior. Fixing it now might expand the scope. That small fraction of decisions was why I kept a dedicated [Flow Judge](workflows.md#who-decides-next). The graph calls it when needed and retains control over what happens after it answers.

## From status conversations to a control panel

Checking multiple workers by asking each one for progress consumed part of the same quota needed for development. Reading recorded state gave me a cheaper view. Typing long topic names over and over also made it too easy to target the wrong one.

The pane pairs actions with a selected topic. The first press arms a confirmation and a second matching press sends it. Today, live tabs identify running graphs independently of which worktree directories happen to exist.

## What the next topic can learn from the last one

I asked workers to leave two kinds of notes in their topic plans. TODOs captured worthwhile work outside the agreed scope. Friction captured where the worker had spent time or tokens needlessly, such as figuring out an unclear instruction, finding a missing command or retrying a blocked operation.

When I finished a worktree, I brought those notes back into planning in the main checkout. That gave me a way to spot patterns across otherwise unrelated topics. If several workers each had to rediscover the same test command, one change to the project's setup notes could save every future worker that search. A recurring problem across projects was a reason to look at the shared skills or tooling.

The distinction still matters. The [driver's TODO step](../driver/todo_node.py) carries confirmed follow-ups into the main checkout's backlog. During [interactive wrap-up](../skills/finish-worktree/SKILL.md), I review costs and friction before removing the worktree and decide which suggestions deserve a change. Some are worth recording and leaving alone.

## When a test starts the test suite

Building this harness took me deeper into Linux process management than I expected. One of the first lessons came from the test runner itself. A test called a tool that started the whole suite again. Each new run reached the same test and started another run. Memory and swap ran out.

The fix was to ask a question before collecting tests. Is this process joining the current run as one of its parallel workers, or trying to start the suite again? The first is necessary for parallel testing. The second must stop at the door.

## When the tests took over the machine

I wrote many of the Git and sandbox defenses test-first. To exercise an attempted unauthorized operation, a test might build a repository, start a sandbox and run a hook. As those tests accumulated, I tried running them in parallel. The suite got through more work at once, but I could barely use the interactive session while it ran.

Choosing a fraction of the resources available at startup worked well for a single suite. Then several isolated topic workers started their own parallel suites. Each could make a reasonable decision in isolation and still leave the machine overloaded. Two suites could each count the same available memory. The machine spent so much time swapping that it became unresponsive. This time both runs were legitimate. Rejecting nested runs could do nothing to help them share capacity.

That led to two complementary controls. Participating launchers coordinate worker counts through shared reservations. Where configured, cgroups constrain the processes that actually run. [How reservations work](testing-the-harness.md#share-capacity-across-worktrees)

## From passing tests to maintainable changes

As more tasks accumulated, I saw the same decision implemented in several places. An agent would patch one path without finding the helper another path already used. Fixing one command could break an assumption elsewhere.

That experience shaped both the engineering skills and the use of complexity measures. Smaller decision functions also gave me a way to test more cases without recreating an entire repository and sandbox for each one. Profiling exposed another cost in repeated Python startup, which informed the move of selected tools to Rust.

[Testing the harness](testing-the-harness.md) · [Current architecture](../ARCHITECTURE.md)
