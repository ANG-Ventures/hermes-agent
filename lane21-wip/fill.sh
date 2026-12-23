while :; do
 o=$(.venv/bin/python -c "
import hermes_cli.kanban_db_schedule as s, hermes_cli.kanban_db as kb, hermes_cli.kanban, hermes_cli.kanban_db_dispatch, tools.kanban_tools, plugins.kanban.dashboard.plugin_api, gateway.kanban_watchers, gateway.kanban_wake_defer, hermes_cli.goals, hermes_cli.model_policy, hermes_cli.config, hermes_cli.main, gateway.run
print('OK', kb.schedule_task is s.schedule_task, kb.schedule_task.__home_session_action__)" 2>&1 | tail -4); echo "$o" | tail -2
 f=$(echo "$o" | sed -n "s#.*cannot import name '.*' from '.*' (.*/repo/\(.*\))#\1#p" | tail -1)
 [ -z "$f" ] && break
 [ "$f" = "$last" ] && break; last=$f
 git ls-files -u -- $f | grep -q . || { echo "not conflicted $f"; break; }
 .venv/bin/python ../ref/graft.py $f; echo $f >> ../ref/ours_filled.txt
done
