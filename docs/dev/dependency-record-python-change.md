# When may a dependency record for another Python be written? (t_03f4d42f)

Design note, follow-up to #1514. No code ships with it. Line numbers are at `ed2a424d378`.

## Answer

A sync may move an install to another Python only when the command is about the environment itself:
`hermes update` or `hermes pm install`. Installing a plugin or using a missing extra must not do it.

| Writer | Record for another Python minor | Why |
|---|---|---|
| Lazy extra (`pm/extras.py:267`) | **Refuse** | The running process can never load the result, and restarting on the same Python does not help. |
| Plugin install at gateway start (`gateway/run_startup.py:63`) | **Refuse** | Nobody asked for a Python change, and nobody is there to see it. |
| `hermes plugins install/update/enable/disable` by hand | **Refuse** | The user asked for a plugin. This is what broke cron on 12-25. |
| `hermes pm install`, `hermes update` by hand | **Allow** | This is the supported way from 3.11 to 3.14. Refusing it would trap old installs. |

"Another Python" means: the lock's Python minor differs from that of the environment the install selects
now (`selected_venv`). It does not mean "differs from the calling process". An old 3.11 shell shim on an
install that already moved to 3.14 may keep installing plugins.

## The Studio's end state

**Today: 3.11.** All seven gateways run 3.11.15, their service files name
`runtime/hermes-agent/venv/bin/python`, and there is no record (read 12-25).

**End state: the lock's 3.14.** This is read from the code; I found no written owner decision, so the owner
should confirm it. `pyproject.toml` calls 3.11 "an install bridge for pre-PM updaters, never a runtime",
limits the lock to 3.14 (line 703), and puts a `python_version >= '3.14'` marker on all 49 core
dependencies. The 3.11 venv therefore cannot be rebuilt from this repo; it can only be kept by hand.

**Until the move, the Studio stays on 3.11 with no record.** The move is one planned step, not a side
effect of a plugin update. Before it:

1. Give scheduled scripts PyYAML. It is not a core dependency; the lock has it only through the `dev` group
   and three third-party packages (`ctranslate2`, `huggingface-hub`, `transformers`). Moving to 3.14 alone
   does not bring it back.
2. Settle the CA bundle. On 12-25 one job failed TLS on 3.14 because it read a different bundle.
3. Check the other packages that only the 3.11 venv has (list on card t_33b1c7f5).
4. Then run `hermes pm install`, change the service files to the 3.14 launcher, and restart once with the
   owner's yes. To undo: restore the service files, move `facts.json` aside, and restart.

## What happens today

Run on a scratch home with a 3.11 caller and the 3.14 lock, stopping at the request to PM's worker:

| Caller | No record (the Studio) | 3.14 record already there |
|---|---|---|
| Lazy extra | sent | refused (`pm/client.py:342`) |
| Plugin install or update | sent | sent |
| `plugins validate --install-deps` | sent | sent |
| `hermes pm install` | sent | sent |

- **A lazy extra can write only the first foreign record.** After that the existing check in
  `pm/client.py` stops it. The Studio has no record, so it is exposed to that first write.
- **A plugin with no Python dependencies writes a record too.** With no record nothing counts as current, so
  any change to an active plugin set builds and records an environment. By the same path, so does
  `plugins disable`.
- **Two more writers.** `plugins validate --install-deps` (`hermes_cli/plugins_cmd_catalog.py:974`), and
  unattended plugin updates when `plugins.auto_apply` is on.

## Who else reads the record

These want the new Python and must keep following the record: `update_completion.py:385`,
`source_completion.py:187`, `plugins_cmd_catalog.py:978`. That is why the guard belongs on the write, not in
`project_python`.

These get a wrong or useless answer on a 3.11 gateway with a 3.14 record:

| Reader | Effect |
|---|---|
| `cron/scheduler_script.py` | Ran scripts on 3.14. Fixed by #1514. |
| `cron/scheduler_worker_env.py:50` | Puts the 3.14 packages on `PYTHONPATH` for cron workers, detached delegates and some kanban workers. Hermes's own start-up removes them; code that runs before it, or without it, sees them. |
| `tools/browser_use_target.py:152` | Runs the 3.11 interpreter against the 3.14 packages. |
| `pm/client.py:342` | Refuses every later lazy extra. |
| `pm/extras.py:285` | Tells the user to restart, which does not help on 3.11. |
| `gateway_launcher_viability.py:55` | With no record, refuses to write a service file for the 3.14 launcher. With one, that check passes, so a regenerated service file starts the gateway on 3.14. The separate check for hand-managed files should still protect the Studio's (not run there). |
| `gateway_runtime_start.py:107` | A client that starts a gateway picks the 3.14 store Python instead of its own. |

## The one guard

In `_sync_locked` (`pm/install.py:1096`), beside the existing lazy-install refusal and before anything is
built. Sketch, not run:

```python
if not current and not repair and (plugins is not None or not explicit):
    built = venv_python_version(selected_venv(paths.repo_root()))
    if built is not None and built != locked_python_minor:
        raise InstallError("venv", "this would move the install from Python 3.11 to 3.14", ...)
```

- **Not a check on `sys.version_info` here.** This code runs in PM's worker, which is already on 3.14, so that
  check would never fire. #1514's follow-up suggested this file; the place is right, but the comparison has
  to be with the selected environment.
- **Fresh installs pass**, because there is no environment to compare with. Installs already on the lock's
  Python pass too. An update to an inactive plugin builds nothing and returns earlier.
- **An unreadable record is not a refusal.** `selected_venv` raises on one; treat that as "unknown" and let the
  sync rebuild, as today.
- **The error must say what `hermes pm install` does:** it moves the install to 3.14, and gateways on 3.11
  will not use the result. The plugin commands already print "Run `hermes pm install` ... then retry"
  (`plugins_cmd.py`, `_admit_and_save_plugin_sets`). On the Studio that advice would cause the move, so that
  line has to change with the guard.

**Cost:** until the Studio moves, changes to active plugins there are refused, including `plugins disable`
(edit `config.yaml` instead). Today they succeed and leave a 3.14 record behind.

**Not covered:** setup commands that call `sync_venv([extra], explicit=True)` (`setup_tts.py`,
`setup_terminal.py`, `tools_config_post_setup.py`, Matrix setup) look the same as `hermes pm install --extra`
and stay allowed. `hermes pm repair` also stays allowed.

## Its test

One file, `tests/pm/test_sync_python_change.py`, calling `_sync_locked` with a fake package that counts
builds, on a scratch install whose selected venv has another Python minor than the lock:

1. Plugin change: raises, 0 builds, no `facts.json`. **Fails on main.**
2. Lazy extra: the same. **Fails on main.**
3. Explicit sync without plugins (`pm install`): 1 build, record written.
4. Selected venv on the lock's minor, plugin change: 1 build, record written.
5. No venv at all, plugin change: 1 build, record written.

A scratch run of case 1's setup, with no selected venv, gave 1 build and a record for the other Python on
main. The five cases themselves are not written.
