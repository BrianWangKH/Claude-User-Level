# Testing the harness without rebuilding the world

A test for an unauthorized Git operation can involve a disposable repository, real refs, a hook subprocess, filesystem permissions and a fresh sandbox. Repeating that setup for every variation of a decision makes feedback slow. Replacing it all with mocks loses the evidence that the boundary works.

## Decide what needs a real process

Take local merge eligibility. We can supply a checked revision, a reviewed revision and a current revision to the [decision functions](../driver/merge_checks.py). Vary each fact independently. A missing fact and an obsolete review should both prevent an unsafe merge.

A separate integration test needs real Git to show that the [merge node](../driver/local_merge_node.py) collected the right facts and acted on the intended branch. A pure decision test cannot catch a command reading the wrong repository.

| Question | Smallest useful setup |
|---|---|
| Does a score exceed the limit? | Function facts and coverage counts |
| Does the driver return to QA after a block? | Graph with controlled gate outcomes |
| Does a stopped run resume on the correct step? | Persisted checkpoint and a new invocation |
| Can generated code change a protected file? | Real restricted child, writable control file and protected file |

## Distinguish a worker from a second suite

A process stack limit cannot prevent a chain of new test runners. Each child starts with a fresh stack. The hook suite instead marks the active session in the environment. An independent invocation that inherits the marker is refused before collection. A pytest-xdist worker belonging to the active session may join it. The same guard applies if a test inside that worker starts the suite again.

To test a tool that invokes pytest, give it a small fixture repository in a temporary directory. That lets the test observe collection, failures and exit codes without asking the harness to test itself recursively. See [hook test convention T7](../hooks/RULES.md#tests).

## Share capacity across worktrees

A topic worker can start a suite that itself launches many test workers. Filesystem isolation keeps the topics apart, but their CPU and memory still come from the same machine.

Imagine 12 available CPUs, a share of one half, sufficient memory and three suites requesting maximum parallelism. If all three independently choose six workers, they request 18. With the [shared ledger](../hooks/lib/suite_ledger.py), the first reserves six. The next sees six free and reserves three. The third sees three free and reserves one. Memory pressure can lower any of those grants.

The launcher takes a short lock while reading reservations and registering a grant. It then holds an exclusive file lock on its own reservation for the life of the suite. Other suites can run concurrently. If the holder exits unexpectedly, a later reader can reclaim a stale reservation by acquiring its lock. A PID alone would be ambiguous across isolated process namespaces.

The [Rust gate runner](../hooks/lib/gate-runner-core/src/ledger/mod.rs) also participates. A reservation estimates demand. It cannot enforce how much memory a child actually allocates. Automatic grants can fall back to one worker after a bounded wait, and fixed counts have their own policy. Optional cgroup limits provide separate containment for configured gate commands.

For gate commands using the [cgroup guard](../hooks/lib/cgroup_guard.py), the shared slice has a memory limit and a default swap allowance of zero. Under sustained memory pressure a command can be killed instead of pushing the workstation into prolonged swapping. A detected out-of-memory kill leaves the gate without a usable result. Investigate the resource limit before treating the output as a test failure.

When tuning throughput, measure interactive responsiveness and completion time across several topics. A faster single suite can still make the workstation unusable.

## Reduce startup costs without sharing mutable state

Many tests copy a home tree into a temporary directory. Starting Python repeatedly in fresh copies can repeat compilation. The test tooling can carry checked-hash bytecode tied to the copied source bytes. It refuses unsuitable destinations and preserves existing files. This keeps the optimization local to the test copies.

Similar reasoning applies to status polling. A status reader can read a recorded result without importing the graph runtime on every request. A scheduler about to start work needs a fresh observation.

## Keep the expensive tests that earn their cost

I introduced complexity measures partly to find logic worth extracting into independently testable functions. Some costs remained in process startup. Selected gate tools moved to Rust, while orchestration stayed in Python. Neither a lower complexity score nor a faster test proves that the system still enforces its boundaries. Keep an end-to-end case for each boundary that matters.

[What the validation exercises](validation.md)
