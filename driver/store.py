"""The graph's checkpointer: a SQLite database at a path the caller passes in (never inside a worktree).

The connection is opened for one use and closed when the block ends, also when the graph fails.
"""

import contextlib
import os
import sqlite3

from langgraph.checkpoint.sqlite import SqliteSaver

from driver import config


@contextlib.contextmanager
def openCheckpointer(dbPath):
	os.makedirs(os.path.dirname(dbPath) or ".", exist_ok=True)  # sqlite makes the file, not the directory
	connection = sqlite3.connect(dbPath, timeout=config.driverValue("driver_sqlite_busy_timeout_seconds"),
		check_same_thread=False)
	try:
		yield SqliteSaver(connection)
	finally:
		connection.close()
