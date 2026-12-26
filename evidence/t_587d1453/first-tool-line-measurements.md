# First word: where a started tool call is held, and what the switch gives (t_587d1453)

50 newest owner-chat first calls (Discord and Telegram, claude-alr) that opened with a tool call, 12-25 22:21 to 22:45 PT.
Sources: the NAS alr relay's phase record, the seats' wirelogs (block order), turns.db, the Studio agent.log.

| Stage | median s | p90 s | owner |
|---|---|---|---|
| connect to the seat | 3.06 | 3.08 | relay (IPv6 dial fault, own card needed) |
| seat, before sending upstream | 0.64 | 2.30 | seat proxy |
| provider first byte | 4.56 | 8.24 | provider |
| generation before the tool call starts | 1.44 | 4.47 | provider |
| generation after the tool call started, HELD | 2.59 | 7.89 | relay |
| seat to relay | 0.00 | 0.02 | network |
| relay to caller | 0.00 | 0.00 | relay |
| whole call | 12.34 | 21.97 |  |
| reply head seen to reply parsed (hermes-agent) | 0.18 | 0.32 | provider adapter |
| reply parsed to tool start (hermes-agent) | 0.12 | 0.28 | gateway |

The held row takes each call's generation time times the share of its stream events after the tool block starts.

## Rig (not live): the same 50 turns replayed at their measured timing, without the 3 s connect

```
first line, off      n=50 p50=10.82 p90=20.16 min=3.01 max=47.54 s
first line, on       n=50 p50=7.53 p90=14.46 min=2.11 max=23.80 s
gain per turn        n=50 p50=2.70 p90=8.13 min=0.29 max=23.74 s
reply complete, off  n=50 p50=10.40 p90=20.03 min=2.66 max=47.16 s
reply complete, on   n=50 p50=10.22 p90=19.82 min=2.67 max=47.18 s
same parsed tool calls off/on: 60 of 60
same final chat off/on: 60 of 60
full line on screen 2.5 s after the reply, turn still running (on): 50 of 50
never two lines at once (on): 60 of 60
fault turns: final chat names only the call that ran (on): 10 of 10
fault turn frames: ['💻 terminal...', '💻 terminal...', '💻 terminal...', '💻 terminal...', '📖 read_file...', '📖 Reading a.py', '📖 Reading a.py']
a turn's frames: ['💻 terminal...', '💻 Running echo xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx...', '💻 Running echo xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx...']
```

## Relay switched off against main (12 cases, same bytes)

```
{"text/v2": [913, "6b5989f6a194a918", [1]], "text/asks": [913, "6b5989f6a194a918", [1]], "tool/v2": [963, "c3d1e97dfcc5f91f", [1]], "tool/asks": [963, "c3d1e97dfcc5f91f", [1]], "thinking+tool/v2": [1443, "b5ef54338334887a", [1]], "thinking+tool/asks": [1443, "b5ef54338334887a", [1]], "empty then good/v2": [1000, "360f738acce6368c", [2, 1]], "empty then good/asks": [1000, "360f738acce6368c", [2, 1]], "late truncated then tool/v2": [1050, "059e02d196dd39e7", [2, 1]], "late truncated then tool/asks": [1050, "059e02d196dd39e7", [2, 1]], "overloaded then good/v2": [913, "61f0809636718e7a", [1, 1]], "overloaded then good/asks": [913, "61f0809636718e7a", [1, 1]]}
{"text/v2": [913, "6b5989f6a194a918", [1]], "text/asks": [913, "6b5989f6a194a918", [1]], "tool/v2": [963, "c3d1e97dfcc5f91f", [1]], "tool/asks": [963, "c3d1e97dfcc5f91f", [1]], "thinking+tool/v2": [1443, "b5ef54338334887a", [1]], "thinking+tool/asks": [1443, "b5ef54338334887a", [1]], "empty then good/v2": [1000, "360f738acce6368c", [2, 1]], "empty then good/asks": [1000, "360f738acce6368c", [2, 1]], "late truncated then tool/v2": [1050, "059e02d196dd39e7", [2, 1]], "late truncated then tool/asks": [1050, "059e02d196dd39e7", [2, 1]], "overloaded then good/v2": [913, "61f0809636718e7a", [1, 1]], "overloaded then good/asks": [913, "61f0809636718e7a", [1, 1]]}
```
