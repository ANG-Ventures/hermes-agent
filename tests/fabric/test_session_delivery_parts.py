"""What is in a message a pool computer is sent, and what runs when a part of it comes again (card t_7891cf7e).

A message is more than one text: it has files, and several can be joined into one turn. The gateway names each part
(``gateway.fabric_turn._parts``) and sends the files; the session process runs what is new
(``fabric.session.deliveries``). Both on the real ``SessionHost`` and the real turn path."""
import asyncio
import base64
import json

import pytest

from agent.image_replay import native_image_handles
from fabric.session.deliveries import left_to_run
from gateway import fabric_turn, inbound_record
from gateway.config import Platform, PlatformConfig
from gateway.inbound_record import Sent
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from gateway.session_envelope import restore_native
from gateway.session_queue_batch import compile_claim
from tests.fabric.handoff_rig import Computer, Stack
from tests.fabric.test_placed_turn_record import answered, chat, sent_to
from tests.fabric.test_session_delivery_once import killed_after_the_send
from tests.fabric.test_session_host import Runner
from tests.fabric.test_session_placement_paths import persisted

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
DM = SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm", user_id="1")


def picture(folder, name="snap.png", more=b""):
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(PNG + more)    # a reader ignores what follows the picture
    return str(path)


def there(tmp_path, monkeypatch, steps):
    """*steps*(say, asked): ``say(entry, ...)`` sends the entries' messages to the real session process, and
    *asked* is what its agent was given for each turn that ran."""
    async def run():
        stack, asked = Stack(tmp_path, monkeypatch), []
        try:
            far = Computer(stack, "host-b").process(connect=True)
            answer = far.run

            def given(user_message, conversation_history):
                asked.append(user_message)
                text = user_message if isinstance(user_message, str) else user_message[0]["text"]
                return answer(text, conversation_history)
            far.run = given

            async def say(*entries):
                return await stack.say("host-b", "", has_history=bool(asked), deliveries=fabric_turn._loaded(entries))
            await steps(say, asked)
        finally:
            stack.close()
    asyncio.run(run())


def entry(text, *sent, pictures=()):
    return fabric_turn._entry("s", text, sent[0].message_id, {"sent": sent},
                              [{"kind": "image", "path": path} for path in pictures])


# ---- 1. a picture the model is given itself


@pytest.mark.parametrize("caption", ["what is on this?", ""], ids=["with a caption", "alone"])
def test_a_picture_in_native_mode_reaches_the_pool_computer(tmp_path, monkeypatch, caption):
    """Prism d20b3374b724: the preparation keeps the picture for the model and leaves the text as it is. The turn for
    the pool computer had the text only, and a picture alone was no message at all."""
    path = picture(tmp_path / "cache")

    async def steps(rig, store, key, session_id, turn):
        waiting = turn(caption, [], persist={"sent": (Sent("m1", words=caption, files=(path,)),)}, pictures=[path])
        [delivery] = (await sent_to(rig, waiting))["deliveries"]
        assert delivery["message"] == caption
        assert [(one["kind"], one["name"], base64.b64decode(one["data"])) for one in delivery["media"]] == [
            ("image", "snap.png", PNG)]
        history = await persisted(store, key, session_id, await answered(rig, waiting))
        [row] = [row["content"] for row in history if row["role"] == "user"]
        assert row.startswith(caption) and f"[Image attached at: {path}]" in row     # found once the chat runs here
    chat(tmp_path, monkeypatch, steps)


def test_the_agent_there_is_given_the_picture_and_a_path_it_can_open(tmp_path, monkeypatch):
    async def steps(say, asked):
        path = picture(tmp_path / "cache")
        ran = await say(entry("what is on this?", Sent("m1", words="what is on this?", files=(path,)), pictures=[path]))
        assert ran["final_response"]
        [content] = asked
        assert [part["type"] for part in content] == ["text", "image_url"]
        assert content[1]["image_url"]["url"].endswith(base64.b64encode(PNG).decode())
        [(_, _, kept)] = native_image_handles(content)
        assert kept != path and str(tmp_path / "host-b") in kept and open(kept, "rb").read() == PNG
    there(tmp_path, monkeypatch, steps)


def test_a_picture_that_waited_through_a_kill_is_sent_with_the_next_message(tmp_path, monkeypatch):
    path = picture(tmp_path / "cache")

    async def steps(rig, store, key, session_id, turn):
        before = await killed_after_the_send(rig, monkeypatch, lambda text, history: turn(
            text, history, persist={"sent": (Sent("m1", words=text, files=(path,)),)}, pictures=[path]))
        resumed = turn("and a coffee", [], message_id="m2")
        assert (await sent_to(rig, resumed))["deliveries"][0] == before[0] and before[0]["media"]
        await answered(rig, resumed)
    chat(tmp_path, monkeypatch, steps)


def test_a_picture_that_cannot_be_sent_is_said_in_the_text(tmp_path, monkeypatch):
    one, two = picture(tmp_path / "cache"), picture(tmp_path / "cache", "big.png", b"x" * 100)
    monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", len(PNG) + 50)
    gone = str(tmp_path / "gone.png")
    [sent] = fabric_turn._loaded([entry("look", Sent("m1", words="look"), pictures=[one, two, gone])])
    assert [item["name"] for item in sent["media"]] == ["snap.png"]
    assert "big.png" in sent["message"] and "gone.png" in sent["message"] and sent["message"].endswith("look")


def test_clips_kept_for_the_model_are_taken_with_the_pictures_and_once():
    from gateway.run import GatewayRunner
    runner = GatewayRunner.__new__(GatewayRunner)
    state = runner._session_state("k").persistent
    state.native_image_paths = ["/c/a.png"]
    state.native_media = {"audio": ["/c/b.mp3"], "video": ["/c/c.mp4"], "video_audio": False}
    assert [(item["kind"], item["path"]) for item in fabric_turn._take_media(runner, "k")] == [
        ("image", "/c/a.png"), ("audio", "/c/b.mp3"), ("video", "/c/c.mp4")]
    assert fabric_turn._take_media(runner, "k") == []


def test_a_turn_that_runs_here_after_all_still_has_its_pictures(tmp_path, monkeypatch):
    """The pin can be taken off between the look at it and the send: the turn's agent here is given the picture."""
    from fabric.session.stub import SessionHosts
    from gateway.run import GatewayRunner
    path, holder = picture(tmp_path / "cache"), GatewayRunner.__new__(GatewayRunner)

    async def steps(rig, store, key, session_id, turn):
        async def unpinned(*_args, **_more):
            return None
        monkeypatch.setattr(SessionHosts, "run", unpinned)
        monkeypatch.setattr(Runner, "_session_state", lambda _self, name: holder._session_state(name), raising=False)
        assert await turn("what is on this?", [], pictures=[path]) is None
        assert holder._consume_pending_native_image_paths(key) == [path]
    chat(tmp_path, monkeypatch, steps)


# ---- 2. a message that comes again with a file it lacked


def test_a_file_that_ran_is_given_again_beside_the_new_one_and_the_model_is_told(tmp_path, monkeypatch):
    """Prism bba7a53c4406: one of two photos was fetched and ran. With both, the message runs for the second one. The
    first stays in it, as the new one can be about it, and the model is told not to do its part twice. With nothing
    new, whatever the paths are, it does not run."""
    async def steps(say, asked):
        def message(folder, *names):
            files = [picture(tmp_path / folder, f"{name}-{folder}.png", name.encode()) for name in names]
            return entry("file these", Sent(None, delivery_id="d1", words="file these", files=tuple(files)), pictures=files)
        await say(message("one", "a"))
        await say(message("two", "a", "b"))
        text = asked[1][0]["text"]
        assert [part["type"] for part in asked[1]] == ["text", "image_url", "image_url"]
        before, new = text.split("\n\n")[0].split("New is:")
        assert "its text" in before and "a-two.png" in before and "Do not do again" in before
        assert "b-two.png" in new and "a-two.png" not in new
        for names in (("a", "b"), ("b",), ("a",)):
            assert (await say(message("three", *names)))["already_ran"] is True
        assert len(asked) == 2
    there(tmp_path, monkeypatch, steps)


# ---- a file the text names by its path


def document(folder, name="doc_0123456789ab_plan.pdf", data=b"%PDF the plan"):
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return str(path)


def note_of(*paths, caption="sum this up"):
    """The text a turn has for documents, as the gateway's preparation writes it."""
    from gateway.run import GatewayRunner
    event = MessageEvent(text=caption, source=DM, message_id="m1", message_type=MessageType.DOCUMENT, media_urls=list(paths),
                         media_types=["application/pdf"] * len(paths))
    return GatewayRunner._prepend_inbound_document_notes(event, caption)


def test_a_document_reaches_the_pool_computer_and_its_text_names_the_file_there(tmp_path, monkeypatch):
    """The text said "It is saved at: <a path of the gateway's disk>", and no such file was on the computer. One
    name begins with the other here."""
    paths = [document(tmp_path / "cache"), document(tmp_path / "cache", "doc_0123456789ab_plan.pdf.sig", b"signed")]
    message = entry(note_of(*paths), Sent("m1", words="sum this up", files=tuple(paths)))
    assert all(path in message["row"]["content"] for path in paths)     # the chat can run here again

    async def steps(say, asked):
        await say(message)
        [text] = asked
        assert str(tmp_path / "cache") not in text and "sum this up" in text
        kept = {path.name: path for path in (tmp_path / "host-b").rglob("doc_*") if path.is_file()}
        assert {name: path.read_bytes() for name, path in kept.items()} == {
            "doc_0123456789ab_plan.pdf": b"%PDF the plan", "doc_0123456789ab_plan.pdf.sig": b"signed"}
        assert all(f"It is saved at: {path}. " in text for path in kept.values())
        assert (await say(message))["already_ran"] is True
    there(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("why", ["gone", "too large"])
def test_a_document_that_cannot_be_sent_is_said_and_runs_when_it_can(tmp_path, monkeypatch, why):
    path = document(tmp_path / "cache")
    message = entry(note_of(path), Sent("m1", words="sum this up", files=(path,)))
    fits = fabric_turn.MEDIA_MAX_BYTES

    async def steps(say, asked):
        if why == "gone":
            (tmp_path / "cache" / "doc_0123456789ab_plan.pdf").unlink()
        else:
            monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 3)
        await say(message)
        assert "could not be sent to this computer" in asked[0] and "sum this up" in asked[0]
        assert path not in asked[0] and "It is saved at: (not on this computer). " in asked[0]
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", fits)
        document(tmp_path / "cache")
        await say(message)
        assert "(not on this computer)" not in asked[1] and "Do not do again" in asked[1]
    there(tmp_path, monkeypatch, steps)


def test_a_document_beside_a_picture_and_one_at_a_public_address(tmp_path, monkeypatch):
    """The picture goes to the model itself, the document to the disk there. An address is as good there as here."""
    seen, plan, url = picture(tmp_path / "cache"), document(tmp_path / "cache"), "https://files.example/a.pdf"
    message = entry(note_of(plan, url), Sent("m1", words="sum this up", files=(seen, plan, url)), pictures=[seen])

    async def steps(say, asked):
        await say(message)
        [[text, image]] = asked
        assert image["type"] == "image_url" and url in text["text"] and "could not be sent" not in text["text"]
        assert plan not in text["text"] and str(tmp_path / "host-b") in text["text"]
    there(tmp_path, monkeypatch, steps)


# ---- 4. messages that were joined into one turn


def texts(*words):
    return [MessageEvent(text=text, source=DM, message_id=f"m{number}") for number, text in enumerate(words, 1)]


def adapter_batch(*events):
    """As the adapter joins texts that come quickly one after the other (``_enqueue_text_event``)."""
    from tests.gateway.test_pending_steer_drain import Adapter

    async def run():
        adapter = Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
        adapter._configure_text_batch_delays()
        adapter._pending_text_batches, adapter._pending_text_batch_tasks = {}, {}
        for event in events:
            adapter._enqueue_text_event(event)
        [joined] = adapter._pending_text_batches.values()
        for task in adapter._pending_text_batch_tasks.values():
            task.cancel()
        return joined
    return asyncio.run(run())


def queue_batch(*events):
    """As the durable queue joins rows that waited together (``session_queue_batch.compile_claim``)."""
    rows = [{"admission_id": event.message_id, "request_id": event.message_id, "seq": seq, "payload": {
        "text": event.text, "native_text_v1": {
            "source": {**DM.to_dict(), "is_bot": False}, "timestamp": "2026-01-01T00:00:00+00:00",
            "event": {"message_id": event.message_id}}}} for seq, event in enumerate(events)]
    return restore_native(json.loads(json.dumps(compile_claim(rows[0], rows)["payload"])))


def as_entry(event):
    inbound_record.note_sent(event)
    return fabric_turn._entry("s", event.text, event.message_id, {"sent": event._made_of})


@pytest.mark.parametrize("join", [adapter_batch, queue_batch])
def test_joined_messages_that_come_again_in_other_company_run_once_each(tmp_path, monkeypatch, join):
    """The joined turn had the first message's id and all the words: one of its messages alone, or with another
    beside it, was a message nobody knew, and ran again."""
    first = as_entry(join(*texts("buy one ticket", "and a coffee")))
    _, second, third = texts("buy one ticket", "and a coffee", "and a tea")
    alone = [as_entry(event) for event in texts("buy one ticket", "and a coffee")]
    regrouped = as_entry(join(second, third))

    async def steps(say, asked):
        await say(first)
        for again in (*alone, first):
            assert (await say(again))["already_ran"] is True
        ran = await say(regrouped)
        assert ran["left_out"] == [regrouped["deliveries"][0]["id"]]
        assert [text.replace("\n\n", "\n") for text in asked] == ["buy one ticket\nand a coffee", "and a tea"]
    there(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("left_out, owners", [(1, 1), (2, 0)])
def test_a_joined_message_is_left_out_of_the_turns_verdict_only_when_all_of_it_was(tmp_path, monkeypatch, left_out, owners):
    """The refusal of a turn takes its messages out of the gateway's record (``input_owners``). A joined message of
    which one half ran now is the turn's."""
    joined = adapter_batch(*texts("buy one ticket", "and a coffee"))

    async def steps(rig, store, key, session_id, turn):
        waiting = turn(joined.text, [], persist={"sent": inbound_record.sent(joined)})
        ids = [delivery["id"] for delivery in (await sent_to(rig, waiting))["deliveries"]]
        assert len(ids) == 2
        ran = await answered(rig, waiting, result={"left_out": ids[:left_out]})
        assert len(ran["input_owners"]) == owners
    chat(tmp_path, monkeypatch, steps)


def test_a_text_that_cannot_be_cut_keeps_the_part_that_ran_and_says_so():
    """What the gateway read for the model stands after the words, so no message's text can be told apart."""
    one, two = Sent("m1", words="read @file:a"), Sent("m2", words="and this")
    alone = entry("read @file:a", one)
    both = entry("read @file:a\nand this\n\na: 1", one, two)
    [delivery] = both["deliveries"]
    [run], new = left_to_run([delivery], [alone["owner"]])
    assert run["message"].startswith("[Sent again.") and run["message"].endswith(delivery["message"])
    assert new == [delivery["parts"][1]["id"]]


def item(tmp_path, number, text, name="", inlined=None):
    """A platform message, with a file of this name or none. *inlined*: the file's text, which its adapter put in."""
    if not name:
        return MessageEvent(text=text, source=DM, message_id=f"m{number}")
    mime, kind = {"png": ("image/png", MessageType.PHOTO), "ogg": ("audio/ogg", MessageType.VOICE)}.get(
        name[-3:], ("text/plain" if inlined else "application/pdf", MessageType.DOCUMENT))
    event = MessageEvent(text=text, source=DM, message_id=f"m{number}", message_type=kind, media_types=[mime],
                         media_urls=[document(tmp_path / "cache", f"doc_0123456789ab_{name}", name.encode())])
    event.record_said(text)
    if inlined:
        event.text = "\n\n".join(filter(None, [f"[Content of {name}]:\n{inlined}", text]))
        event.media_text_inlined = [True]
    return event


def prepared(monkeypatch, *events):
    """The deliveries of *events* joined while a turn ran, with the text the gateway's own preparation makes of them: a
    picture is described, a voice note is heard, a document is named."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.run import GatewayRunner
    from gateway.run_inbound_transcription import transcript_note

    async def describe(**_asked):
        return json.dumps({"success": True, "analysis": "A cat.\n\nIt sits on a mat."})
    monkeypatch.setattr("tools.vision_tools.vision_analyze_tool", describe)
    waiting = {}
    for event in events:
        merge_pending_message_event(waiting, "chat", event, merge_text=True)
    joined, runner = waiting["chat"], GatewayRunner.__new__(GatewayRunner)
    inbound_record.note_sent(joined)
    of = {kind: [path for path, mime in zip(joined.media_urls, joined.media_types) if mime.startswith(kind)]
          for kind in ("image", "audio")}
    text = asyncio.run(runner._enrich_message_with_vision(joined.text, of["image"])) if of["image"] else joined.text
    for path in of["audio"]:
        text = runner._prepend_media_prefix(transcript_note("Hello.\n\nIt is me.", path), text)
    text = runner._prepend_inbound_document_notes(joined, text)
    return fabric_turn._entry("s", text, joined.message_id, {"sent": inbound_record.sent(joined)})["deliveries"]


@pytest.mark.parametrize("messages", [
    [("buy one ticket",), ("what is this?", "b.png")],
    [("what is this?", "b.png"), ("buy one ticket",), ("", "c.png")],
    [("", "b.ogg"), ("sum this up", "c.pdf"), ("buy one ticket",)],
    [("buy one ticket",), ("sum this up", "c.txt", "a list\n\nof things"), ("and a coffee",)],
    [("buy one ticket",), ("", "c.txt", "a list\n\nof things")],
    [("", "c.txt", "a list"), ("buy one ticket",)],
    [("the same", "b.png"), ("the same", "c.png")]],
    ids=["a described picture", "pictures about a text", "a voice note and a document", "a file's text before its caption",
         "a file's text at the end", "a file's text at the start", "one caption for two"])
def test_each_joined_message_has_its_own_text_and_files(tmp_path, monkeypatch, messages):
    """What the gateway says of a file stands before all of the words, and a file's own text before its caption."""
    deliveries = prepared(monkeypatch, *(item(tmp_path, number, *one) for number, one in enumerate(messages, 1)))
    alone = [prepared(monkeypatch, item(tmp_path, number, *one))[0] for number, one in enumerate(messages, 1)]

    def shape(one):
        text, files = one["message"], one.get("media", ())
        for file in files:
            text = text.replace(file["stands"], file["path"])
        return one["id"], text, [file["path"] for file in files]
    assert [shape(one) for one in deliveries] == [shape(one) for one in alone]


@pytest.mark.parametrize("messages", [
    [("yes", "b.pdf"), ("", "c.txt", "no\nyes")],
    [("yes", "b.pdf"), ("go", "c.txt", "a list\nyes")],
    [("look", "b.txt", "one"), ("", "c.txt", "two"), ("", "d.txt", "three")]],
    ids=["a file ends with the words", "a file before a caption does", "two files' texts in a row"])
def test_a_joined_turn_in_which_it_cannot_be_told_whose_a_text_is_stays_whole(tmp_path, monkeypatch, messages):
    """No message is given another one's text: the turn is one delivery with the names of all, as before."""
    [whole] = prepared(monkeypatch, *(item(tmp_path, number, *one) for number, one in enumerate(messages, 1)))
    assert len(whole["parts"]) == sum(bool(one[0]) + (len(one) > 1) for one in messages)
    assert len(whole["media"]) == sum(len(one) > 1 for one in messages)


def test_a_join_keeps_each_messages_own_files_through_the_restart_spool_and_the_profiles_cache(tmp_path, monkeypatch):
    """Telegram notes each item as it came (its batch joins the files before it marks the join); a profile of its own
    moves them; a restart stores lists."""
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs
    from gateway.run_inbound_media import rehome_inbound_media
    launch, active = tmp_path / "launch", tmp_path / "active"
    monkeypatch.setattr("gateway.run_inbound_media.get_routing_process_hermes_home", lambda: launch)
    monkeypatch.setattr("gateway.run_inbound_media.get_hermes_home", lambda: active)
    (launch / "cache").mkdir(parents=True)
    one, two = (MessageEvent(text="", source=DM, message_id=name, message_type=MessageType.PHOTO, media_types=["image/png"],
                             media_urls=[picture(launch / "cache" / "images", f"{name}.png", name.encode())])
                for name in ("m1", "m2"))
    alone = [{part["id"] for part in fabric_turn._parts("s", inbound_record.sent(event)[0])} for event in (one, two)]
    inbound_record.note_sent(one)
    one.extend_media(two)
    inbound_record.mark_merged(one, two)
    stored, refused = event_fields(one)
    assert refused is None
    again = MessageEvent(text="", source=DM, **{name: value for name, value in event_kwargs(
        json.loads(json.dumps(stored))).items() if name not in ("text", "source")})
    rehome_inbound_media(again)
    assert all(str(active) in path for path in again.media_urls)
    assert [{part["id"] for part in fabric_turn._parts("s", sent)} for sent in inbound_record.sent(again)] == alone


def ids(event):
    return {part["id"] for one in inbound_record.sent(event) for part in fabric_turn._parts("s", one)}


@pytest.mark.parametrize("delivery_id", [None, "as sent"], ids=["telegram", "slack"])
def test_an_edit_in_the_queue_is_one_new_text(delivery_id):
    """Prism e3e6e5af2cfc: also where the event keeps what was typed first, and where the adapter's name stands for the
    words (Slack)."""
    first, second = texts("buy one ticket", "and a coffee")
    first.delivery_id = delivery_id
    first.record_said(first.text)
    before = ids(first)
    first.text = "buy two"
    inbound_record.mark_edited(first)
    assert [one.words for one in inbound_record.sent(first)] == ["buy two"]
    assert not ids(first) & before
    joined = adapter_batch(first, second)
    joined.text = "buy three"
    inbound_record.mark_edited(joined)
    assert [one.words for one in inbound_record.sent(joined)] == ["buy three"]


def test_an_album_of_forwards_keeps_each_captions_own_name():
    """Prism e18f5a3d7fdf: nobody typed a forward's caption here, so it is read from the text, which Telegram's batch
    joins before it marks the join."""
    from plugins.platforms.telegram.adapter import TelegramAdapter

    def item(number, caption):
        event = MessageEvent(text=caption, source=DM, message_id=f"m{number}", message_type=MessageType.PHOTO)
        event.record_said(caption, forwarded=True)
        return event
    captions = ("buy one ticket", "and a coffee")
    adapter, pending = TelegramAdapter(PlatformConfig(enabled=True, token="t")), {}
    for number, caption in enumerate(captions, 1):
        adapter._merge_into_pending(pending, "album", item(number, caption))
    [album] = pending.values()
    assert all(caption in album.text for caption in captions)
    assert ids(album) == ids(item(1, captions[0])) | ids(item(2, captions[1]))


def test_an_unread_voice_steer_is_named_as_the_voice_note_it_was(tmp_path):
    """Prism 69b4b4184eb5: the leftover was named by the transcript, the note itself by what was typed in it."""
    from gateway.run import GatewayRunner
    from gateway.run_busy import leftover_steer_display_metadata, steer_with_provenance
    from tests.agent.test_steer_leftover_identity import _Control
    clip = tmp_path / "note.ogg"
    clip.write_bytes(b"OggS")
    note = MessageEvent(text="", source=DM, message_id="m1", message_type=MessageType.VOICE, media_urls=[str(clip)],
                        media_types=["audio/ogg"])
    note.record_said("", [str(clip)])
    alone = ids(note)
    inbound_record.heard(note, [{"path": str(clip), "transcript": "buy one ticket"}])
    agent = _Control()
    assert steer_with_provenance(agent, agent.steer, "buy one ticket", internal=False, event=note)
    left = agent._drain_pending_steer()
    meta = leftover_steer_display_metadata(agent, left)
    assert ids(GatewayRunner._leftover_steer_event(left, meta, DM, None)) == alone
    assert {part["id"] for one in inbound_record.leftover_sent(meta, DM) for part in fabric_turn._parts("s", one)} == alone


def test_a_file_that_could_not_be_sent_runs_when_it_comes_again_and_can(tmp_path, monkeypatch):
    """Prism 6c086199009a: the computer kept the file's name though the model had only the line that it was missing.
    The same line a second time is nothing new."""
    path = picture(tmp_path / "cache")

    def message():
        return entry("look", Sent("m1", words="look", files=(path,)), pictures=[path])

    async def steps(say, asked):
        fits = fabric_turn.MEDIA_MAX_BYTES
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", len(PNG) - 1)
        await say(message())
        assert isinstance(asked[0], str) and "could not be sent" in asked[0]
        assert (await say(message()))["already_ran"] is True
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", fits)
        await say(message())
        assert [part["type"] for part in asked[1]] == ["text", "image_url"]
        assert (await say(message()))["already_ran"] is True and len(asked) == 2
    there(tmp_path, monkeypatch, steps)


def test_a_file_that_ran_and_cannot_be_sent_now_is_nothing_new(tmp_path, monkeypatch):
    """Prism 02237485a9aa: an older message that waited took the room of the turn, and the message whose clip had run
    counted as one with something new."""
    path = picture(tmp_path / "cache")
    message = entry("look", Sent("m1", words="look", files=(path,)), pictures=[path])

    async def steps(say, asked):
        await say(message)
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", len(PNG) - 1)
        assert (await say(message))["already_ran"] is True and len(asked) == 1
    there(tmp_path, monkeypatch, steps)


def test_a_file_the_computer_could_not_use_runs_when_it_can(tmp_path, monkeypatch):
    """Prism ada9041cd3aa: no ffmpeg there, and the clip was kept as given. While it still cannot be used the message
    is nothing new; once it can, it runs."""
    import agent.media_input as media_input
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"a clip")
    message = fabric_turn._entry("s", "watch", "m1", {"sent": (Sent("m1", words="watch", files=(str(clip),)),)},
                                 [{"kind": "video", "path": str(clip), "with_audio": True}])

    def no_ffmpeg(path, **_more):
        raise media_input.MediaUnavailable("ffmpeg is not installed")

    async def steps(say, asked):
        monkeypatch.setattr(media_input, "prepare_video", no_ffmpeg)
        await say(message)
        assert "ffmpeg is not installed" in str(asked[0]) and str(asked[0]).count("watch") == 1
        assert (await say(message))["already_ran"] is True and len(asked) == 1
        monkeypatch.setattr(media_input, "prepare_video", lambda path, **_more: media_input.PreparedMedia(
            "video", path, [{"type": "text", "text": "[frames]"}], "[Video attached]"))
        await say(message)
        assert asked[1][-1]["text"] == "[frames]" and "Do not do again" in asked[1][0]["text"]
        assert (await say(message))["already_ran"] is True and len(asked) == 2
    there(tmp_path, monkeypatch, steps)


def test_a_message_that_waits_has_the_files_of_its_last_delivery(tmp_path):
    """Prism 6c086199009a: a restart cleared the cache; the message came again with a good copy, and the old path was
    sent. It keeps its place."""
    def message(folder):
        path = picture(tmp_path / folder, f"{folder}.png")
        return entry("look", Sent("m1", words="look", files=(path,)), pictures=[path])
    fabric_turn.hold(tmp_path, "s", message("one"))
    fabric_turn.hold(tmp_path, "s", entry("and this", Sent("m2", words="and this")))
    (tmp_path / "one" / "one.png").unlink()
    held = fabric_turn.hold(tmp_path, "s", message("two"))
    assert [one["message"] for one in held] == ["look", "and this"]
    [look, _] = fabric_turn._loaded(held)
    assert [item["name"] for item in look["media"]] == ["two.png"] and look["message"] == "look"


@pytest.mark.parametrize("again", [["and a coffee"], ["buy one ticket", "and a coffee"]], ids=["one of them", "both, apart"])
def test_a_joined_message_that_comes_again_alone_is_one_row_of_the_gateways_record(tmp_path, monkeypatch, again):
    """Prism 54ff818fe9cc: the computer left it out, and the gateway's record had its text a second time, as a new
    request to a chat that runs here again. A message of which no other row tells keeps its own."""
    joined = adapter_batch(*texts("buy one ticket", "and a coffee"))
    alone = {event.text: event for event in texts("buy one ticket", "and a coffee")}

    async def steps(rig, store, key, session_id, turn):
        def rows():
            return [row["content"] for row in store.load_transcript(session_id, repair_alternation=False) if row["role"] == "user"]

        async def left_out(event, count):
            waiting = turn(event.text, store.load_transcript(session_id), message_id=event.message_id, persist={"sent": inbound_record.sent(event)})
            ids = [one["id"] for one in (await sent_to(rig, waiting, count))["deliveries"]]
            await persisted(store, key, session_id, await answered(
                rig, waiting, reply="", result={"already_ran": True, "left_out": ids}, count=count))
        await persisted(store, key, session_id, await answered(rig, turn(
            joined.text, [], persist={"sent": inbound_record.sent(joined)})))
        for count, text in enumerate(again, 2):
            await left_out(alone[text], count)
        assert rows() == [joined.text]
        [other] = texts("a tea")
        other.message_id = "m9"
        await left_out(other, len(again) + 2)       # it ran there, and a kill left no row of it here
        assert rows() == [joined.text, "a tea"]
    chat(tmp_path, monkeypatch, steps)


def test_a_message_that_waits_and_comes_again_with_one_more_file_is_sent_once(tmp_path, monkeypatch):
    """Prism a0a64503d719: both deliveries were sent, the first file took the room of the turn twice, and the new one
    was left out. An edit is another message, and keeps waiting beside it."""
    one, two = picture(tmp_path / "cache", "a.png"), picture(tmp_path / "cache", "b.png", b"b")

    def message(*files, words="look"):
        return entry(words, Sent("m1", words=words, files=files), pictures=files)
    fabric_turn.hold(tmp_path, "s", message(one))
    fabric_turn.hold(tmp_path, "s", message(one, words="look again"))
    fabric_turn.hold(tmp_path, "s", entry("and this", Sent("m2", words="and this")))
    held = fabric_turn.hold(tmp_path, "s", message(one, two))
    assert [kept["message"] for kept in held] == ["look", "look again", "and this"]
    monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 3 * len(PNG) + 1)
    first, edit, _ = fabric_turn._loaded(held)
    assert [item["name"] for item in first["media"]] == ["a.png", "b.png"] and first["message"] == "look"
    assert [item["name"] for item in edit["media"]] == ["a.png"]


@pytest.mark.parametrize("kind", ["image", "audio", "video"])
def test_a_files_name_shows_no_card_number(tmp_path, monkeypatch, kind):
    """Prism a2954926f577, ab6ce7e28462: the row, the line of a file that is not sent, and its name there."""
    from tests.gateway.test_card_mask_stores import VISA, _setting
    number = "".join(filter(str.isdigit, VISA))
    path = picture(tmp_path / "cache", f"{number}.png")
    with _setting(True):
        kept = fabric_turn._entry("s", "look", "m1", {"sent": (Sent("m1", words="look", files=(path,)),)},
                                  [{"kind": kind, "path": path}])
        sent = fabric_turn._loaded([kept])
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 1)
        unsent = fabric_turn._loaded([kept])
    assert number[-4:] in kept["row"]["content"] and "could not be sent" in unsent[0]["message"]
    assert number not in json.dumps([kept["row"], sent, unsent])
    assert kept["deliveries"][0]["media"][0]["path"] == path     # where the file is opened


def test_an_edit_of_a_hidden_number_has_the_name_its_stored_copy_has():
    """Prism 3c9dd35ac239 asks for a name by the words as typed. The durable queue and the restart spool keep them
    masked, so the same message read back from there would be another one and run twice."""
    from tests.gateway.test_card_mask_stores import VISA, _setting
    event = MessageEvent(text=f"Card: {VISA}\nCVC: 817", source=DM, message_id="m1")
    with _setting(True):
        stored = inbound_record.admitted(None, event)
        assert "817" not in stored.text
        assert ids(stored) == ids(event)


def test_a_hidden_number_gives_a_message_one_name_alone_joined_and_stored():
    """Prism 378039b56a66: the restart spool hides a CVC by the card in the message it was joined with. Live, and when
    it comes again alone, no card is near it: the same message had another name, and ran again."""
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs
    from tests.gateway.test_card_mask_stores import VISA, _setting
    words = (f"Card: {VISA}", "CVC: 817\nSubmit the purchase")
    with _setting(True):
        joined = adapter_batch(*texts(*words))
        alone = set().union(*(ids(event) for event in texts(*words)))
        fields, refused = event_fields(joined)
        text, stored = inbound_record.spooled(None, fields, DM, joined.text)
        assert refused is None and "817" not in json.dumps(stored["_made_of"]) and "817" not in text
        again = MessageEvent(text=text, source=DM, **{name: value for name, value in event_kwargs(
            json.loads(json.dumps(stored))).items() if name not in ("text", "source")})
        assert ids(again) == ids(joined) == alone
        assert not ids(texts("x", "CVC: 817\nCancel the purchase")[1]) & alone
    with _setting(False):       # nothing is hidden, so nothing is left out of the name
        assert ids(texts("CVC: 817")[0]) != ids(texts("CVC: 818")[0])


def test_a_transcribed_clip_still_names_its_message_beside_a_photo(tmp_path, monkeypatch):
    """Prism 800940ba2850: the clip has left ``media_urls`` once it is transcribed; the replay dropped its name."""
    from gateway.run_inbound_media import rehome_inbound_media
    monkeypatch.setattr("gateway.run_inbound_media.get_routing_process_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("gateway.run_inbound_media.get_hermes_home", lambda: tmp_path)
    note, photo = tmp_path / "note.ogg", picture(tmp_path / "cache")
    note.write_bytes(b"OggS")
    event = MessageEvent(text="", source=DM, delivery_id="d1", message_type=MessageType.PHOTO,
                         media_urls=[str(note), photo], media_types=["audio/ogg", "image/png"])
    before = ids(event)
    inbound_record.note_sent(event)
    event.media_urls, event.media_types = [photo], ["image/png"]
    rehome_inbound_media(event)
    assert ids(event) == before


def test_no_name_of_a_part_shows_what_the_turn_hides(tmp_path):
    """Prism 3c9dd35ac239: a CVC is one only beside its card, which another of the joined messages holds."""
    from tests.gateway.test_card_mask_stores import VISA, _setting
    with _setting(True):
        kept = entry(f"Card: {VISA}\nCVC: 817", Sent("m1", words=f"Card: {VISA}"), Sent("m2", words="CVC: 817"))
        sent = fabric_turn._loaded([kept])
    assert "817" not in json.dumps([[part["what"] for part in one["parts"]] for one in sent])
    assert "CVC: 817" not in json.dumps([kept, sent]) and VISA not in json.dumps([kept, sent])


def test_old_files_of_turns_are_forgotten_there(tmp_path):
    import os

    from fabric.session.deliveries import user_message
    item = {"kind": "image", "name": "../../snap.png", "data": base64.b64encode(PNG).decode()}
    root = tmp_path / "cache" / "documents" / "native-inputs"
    user_message(tmp_path, [{"id": "a", "message": "x", "media": [item]}])
    [first] = root.iterdir()
    assert [file.name for file in first.iterdir()] == ["snap.png"]
    os.utime(first, (1, 1))
    user_message(tmp_path, [{"id": "b", "message": "y", "media": [{**item, "data": base64.b64encode(PNG + b"2").decode()}]}])
    assert first not in list(root.iterdir()) and len(list(root.iterdir())) == 1
