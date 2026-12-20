# Structural changes

Identify callers and pin observable behavior before moving logic. Separate policy from I/O at an existing boundary. Migrate callers together and check return values, exceptions and side effects. Remove obsolete paths only after checking references and verifying the replacement.
