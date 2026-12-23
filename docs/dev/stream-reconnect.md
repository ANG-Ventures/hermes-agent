# Output that outlives a transport reconnect

A stream consumer outlives a transport reconnect. Gateway construction supplies an `adapter_resolver` bound to the
conversation source; sends and edits resolve the current owner rather than retaining a disconnected transport.

Buffered lifecycle digests rebind both primary and fallback references by retired-object identity on reconnect,
keeping other profiles untouched.

Regression: `tests/gateway/test_reconnect_output_consumers.py`.
