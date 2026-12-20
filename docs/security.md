# Trust boundaries

The harness has to run code that an agent just wrote. A test can execute arbitrary instructions even when its filename and assertions look reasonable. Review both the authority of the caller and the authority inherited by its child processes.

| Boundary | Control | Limit |
|---|---|---|
| Conversation and role tools | [Settings](../settings.json), role settings and native Bash sandbox | The Claude Code process itself runs as the signed-in user. |
| Approved plan | [Node input checks](../driver/nodes.py) compare copied bytes with a fingerprint in the checkpoint | This detects changes where checked. It cannot decide whether a plan is correct. |
| Role edits | [Role guard](../driver/role_guard.py) compares snapshots and protected path classes | It detects differences after execution. It cannot undo every side effect. |
| Gate execution | Sandboxed commands, protected inputs and optional resource limits | Inspect each launcher and its actual configuration. |
| Integration | [Merge checks](../driver/merge_checks.py) relate test and review facts to Git state | A valid record cannot establish untested behavior. |

## Follow the execution path

Claude Code uses its native sandbox for Bash and permissions for built-in tools. Keep `permissions.blockReadsOutsideWorkingDirectories` and `permissions.blockWritesOutsideWorkingDirectories` enabled in the home settings. The built-in Read, Write and Edit tools rely on file permissions outside the Bash sandbox. Review additional working directories before granting access to shared scratch space.

The driver supplies role-specific restrictions and scratch locations. There is no second driver-imposed Landlock layer around Claude Code. An alternate executor must establish its own equivalent enforcement.

Gate commands have a different path. For the shared launcher, bubblewrap establishes the filesystem and network view before an optional pinned Landlock launcher further restricts the child. Native lint and red checks have their own requirements. See [launcher details](../ARCHITECTURE.md#optional-landlock-gate-profile).

## Protect the next run

If a role can replace packages loaded later by a more privileged process, the damage can outlive its worktree. Sessions and roles use private writable uv caches with prepared wheels as inputs. Gate commands mount those wheels read-only. The driver keeps its regular cache.

Before changing permissions, check which process writes the path, which process later consumes it, and what happens when access fails. Test a permitted operation alongside the denied one. A launcher that never starts can otherwise look like successful isolation.
