# Boundaries and state transitions

Partition inputs by outcome. For each threshold choose the nearest valid values on both sides and the threshold itself. Include empty or missing inputs when meaningful. For stateful operations, exercise the same action twice, an invalid ordering and cleanup after failure. Assert both the response and lasting state.
