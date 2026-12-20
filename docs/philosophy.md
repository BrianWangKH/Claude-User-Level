# What I want to delegate

I want to agree on a set of topics, leave them running, and come back to the decisions that genuinely need me. The rest of my time should go toward understanding problems, refining requirements, and planning what comes next.

**That only works if the workflow carries my judgment with it.**

The engineering principles I would apply myself are built into the roles, gates, and graph. Failed checks and reviews trigger targeted repairs. The workflow adapts to what it discovers, while safety boundaries limit what each role can do. Decisions that exceed the authority I have delegated come back to me.

Planning is where I invest my attention up front. I question assumptions, challenge proposals, and look for simpler solutions before opening a topic, so I don't have to direct every step afterwards.

## Keep the requirement open when a design fails

A design review can go wrong in two steps. Someone proposes a solution, then discovers a risk in that solution and concludes that the original request is impossible. I want to know which assumption created the risk. Often it belongs to the proposed design.

Take the requirement that a role must stay out of another role's workspace. Asking a model to attempt a forbidden operation makes the experiment depend on its willingness to cooperate. A refusal leaves the actual boundary untested. Relaxing the role's instructions would change the system we wanted to test.

The useful separation is between choosing an action and enforcing a restriction. A script can supply a known tool request while the real client enforces its permissions. Pair the forbidden operation with one that should succeed. Now a model can change how it responds to instructions without taking our ability to test isolation with it.

## Which parts should actually be shared?

When minor fixes and features both needed QA, development and review, it was tempting to extract two reusable subgraphs. I kept one.

The implementation rules really are shared. If QA adds a test, that test goes through its own checks. If the test exposes a bug, development can pick it up. If the next repair only touches production code, there is no reason to call QA again just to hand the work back.

Review looked similar on a diagram. Then I asked a question that changed the design. **Who needs the specification inferred by the reviewer?**

For a feature, a verifier needs it to compare what the code appears to do with what we agreed to build. Showing the reviewer the plan would give away the answer. For a fix, the reviewer needs the original request, and there is no separate verifier waiting for an inferred specification. Asking for one would cost tokens to produce a document nobody uses.

That is why the [implementation subgraph is shared](../ARCHITECTURE.md#reuse-across-workflows) and review stays with each parent. The information each role should see matters more than matching boxes on a diagram.

## Where did the tokens go?

When coordination got expensive, I first [compacted the conversation at phase boundaries](evolution.md#first-shrink-the-coordinators-context). That reduced what the next call had to read. Looking at what the coordinator actually did led to a better question. If the tests have been committed and the only next step is to start development, why make a model call to choose it?

I use the same test for smaller tasks. When agents keep writing the same utility, I keep the script and teach a skill when to call it. When I keep asking for status, I want a button that reads the recorded state. When two findings imply different interpretations of the plan, that is a call worth making.

## Sometimes I want the more expensive model

Handing a well-defined repair to smaller models can save tokens on expensive calls. It also buys those savings with time. Each handoff means another role has to read enough code to understand the problem.

If all I have is a symptom, the person or model that finally understands the cause is often in the best position to write the regression test and the fix. That is why [hot fix](workflows.md) keeps those steps together. I am willing to spend more on diagnosis to avoid paying for the same investigation twice. I still want an independent review.

## Whose attention does this decision need?

If I assign a well-defined task to Haiku and have to answer every question it raises, some of the cost has simply moved onto my calendar. Each interruption means loading the problem back into my head. I want a role to be able to stop when it is unsure without making me the first person it interrupts.

I think of this like throwing an exception. The worker describes what it cannot decide. The parent graph can catch that request and ask the [Flow Judge](workflows.md#who-decides-next) to read the plan and the evidence. If the agreement already settles the question, the graph can send the work back with a decision. If answering would change the agreement, the question should reach me.

Suppose the plan explicitly says to preserve retry behavior. A reviewer spots a new retry loop. The judge can send that regression back for repair. Deciding whether the product should retry a failed payment in the first place is a different question. I want to be interrupted for that one.

## What will the next change cost?

A command picks the wrong target branch. An agent adds a fallback. The command works again. A month later another command picks a different target because it still uses the original resolver.

Before accepting the patch, I want to know who else makes that decision and why the existing helper was insufficient. Two small functions can pass every complexity check and still disagree about the same policy. That is where [engineering guidance](../skills/clean-code/SKILL.md) and review earn their keep.

I also want each worktree to leave something useful behind. If several workers lost time finding the same fixture, their [friction notes](evolution.md#what-the-next-topic-can-learn-from-the-last-one) tell me where a single improvement can help every future topic.

## What evidence would change the design?

A list of bugs a gate caught makes a good case for keeping it. I also want to know what slipped through, how often it blocked a valid change, and how much unnecessary work it prevented downstream. A cheap check that catches a problem before a full suite can save an entire test run. A slow check may still be the only place we exercise a real security boundary.

The same question applies when replacing a workflow. Before deleting the old one, identify the guarantees worth keeping and show where the new one enforces them. Writing down why a safeguard existed will not protect the next run.

## What stays with me?

I can ask an agent to investigate, propose a design, implement it and challenge the result. I still need to understand why the design fits, what I gave up to choose it and what evidence would make me change my mind.
