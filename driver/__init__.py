"""langgraph-driver: the flow graph, its role and gate nodes, and the executor adapters.

Decoupled from hooks/: nothing here imports a hook module. Values come from config/home.json.
"""

import os

from driver import config

for _name, _value in config.driverValue("driver_tracing_off_env").items():
	os.environ[_name] = _value  # before any graph-library import, in this process and in every child it starts
