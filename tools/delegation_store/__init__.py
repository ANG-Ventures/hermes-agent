"""Parts of the durable background-delegation registry (``tools/async_delegation_store.py``).

- ``caller_stack``: the caller frames stamped on a cancelled record.
- ``choose``: a unit whose row and JSON record differ: the one to go on with.
- ``held``: finished results waiting for a person to repair the registry: the log line and the refused turn's text.
- ``records``: what a record must look like before a reader may use it.
- ``sidecars``: bodies of settled records kept in files beside the registry, and the stubs left in it.
- ``spill``: a finished result kept in a file while its unit cannot take the registry lock, and the lock retries.
- ``units``: one row per unit beside the JSON file, behind the switch ``records.delegation_units``.
"""
