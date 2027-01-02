# Runbook: `records.decisions` on and off

`decisions` holds each ruling, waiver and model route said in a comment, and the message that each operator override cites.
The rows are written on every board, whatever the switch says. With `records.decisions: "on"` only the rows answer: an
override from before the rows, whose event no rebuild has read, is then no ruling, and a foreign session can act against
it. So the order below is not optional. An operator sets the switch. Hermes does not check the order itself: the switch is a
line in `config.yaml`, which no command writes.

## Before `on`

1. Restart every process that writes the boards on a build with this file: each gateway, the dispatcher, the dashboard. An
   older one writes overrides without their row.
2. On every board: `hermes kanban --board <board> records rebuild --apply`.
3. On every board: `hermes kanban --board <board> records rebuild --check`. It must exit with 0 on each. If one does not, the
   switch stays off: the command names what is missing. `--apply` cannot cure a proven ruling whose row a rebuild wrote, as no
   reader accepts such a row: the command lists those cards, and each ruling has to be said again in a new comment.
4. Set `"shadow"` and let real cards move for 30 minutes. Count `record_mismatch name=decisions` in the logs: it must be 0.
5. Run step 3 once more, then set `"on"`. No restart is needed.

Steps 2 and 3 in one go, for every board that is not archived. It ends with the boards that are not ready; go on only when
none stands after `not ready:`:

```sh
bad=; boards=$(hermes kanban boards list --json | python3 -c 'import json, sys; print(*(b["slug"] for b in json.load(sys.stdin)))') ||
  bad=" the list of boards"
for board in $(echo $boards); do
  hermes kanban --board "$board" records rebuild --apply && hermes kanban --board "$board" records rebuild --check ||
    bad="$bad $board"
done; echo "not ready:$bad"
```

Do steps 2 and 3 again after an import of an older archive, after a restore of a snapshot from before the rows, and after any
time with `records.mandatory_writes: "shadow"`.

## Off again

Set `"off"`. The readers use the comments and events again within a second. The rows are still written, so `on` can follow
later.

`records rebuild --undo` deletes rows that the switch reads, so it is refused while the switch, `records.prs` or
`records.reviews` is `"on"`. It leaves a row that live work wrote or said again. After an undo, start at "Before `on`".

## After a recovery

A replay of the journal (`hermes_cli/kanban_journal_replay.py`) writes the row of each override it restores.
`override_record_failures` in its result must be 0. If it is not, run step 2 on the recovered board.
