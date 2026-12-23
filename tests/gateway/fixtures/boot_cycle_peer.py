"""One half of an import cycle through ``run_agent`` (the other half: ``boot_preload_turn_daemon``)."""
import time

time.sleep(.5)  # let the preload thread, which holds run_agent, block on this module first
from run_agent import AIAgent  # noqa: E402,F401
