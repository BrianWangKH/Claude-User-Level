# Choosing a stopping point

## A shared decision

A command and a dashboard disagree about whether a run is active. Both infer activity from a directory. A completed run can leave the directory behind, and the directory can disappear while the run is still alive.

Find the component that already knows the run identity and process state. If both clients promise the same answer, move both onto that decision in one reviewable task. Verify the two counterexamples through both clients. A later task can add historical filters without affecting correctness. Splitting by client would preserve conflicting answers at the first merge.

## A data migration

A reader needs to understand a new record format. First prove it can read both formats while writers still emit the old one. That task can stop with a working reader and unchanged data. Before a writer emits the new format, establish which deployed readers can encounter it and how rollback will read records already written. If old readers remain supported, keep the writer compatible or defer the switch.

A branch revert cannot recover discarded data. Put the recovery check before the first destructive operation. Remove transitional handling only when the compatibility obligation has ended.
