from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sim.clock import FixedClock
from sim.db.models import Channel, Chat, ChatEvent, Client, ClientIdentity, MediaAsset, Message
from sim.domain.enums import (
    Author,
    Direction,
    EventKind,
    MediaKind,
    MediaSource,
    MessageKind,
    MessageStatus,
    UnderstandingStatus,
)
from sim.ports import InboundAttachment, InboundMessage, Peer
from sim.services.deps import Deps
from sim.services.inbox import Inbox
from tests.services.conftest import Fakes
from tests.services.factories import all_rows, fresh, make_channel, make_persona

PEER = Peer(external_id="555", access_hash="hash-1", name="Дима", username="dima",
            phone="+380000000000")


async def channel(db: AsyncSession) -> Channel:
    return await make_channel(db, await make_persona(db))


def inbound(channel_id: int, clock: FixedClock, external_id: str = "1", text: str = "привет",
            attachment: InboundAttachment | None = None) -> InboundMessage:
    return InboundMessage(channel_id=channel_id, peer=PEER, external_id=external_id, text=text,
                          sent_at=clock.now() - timedelta(seconds=1), attachment=attachment)


async def the_chat(db: AsyncSession) -> Chat:
    [chat] = await all_rows(db, select(Chat))
    return chat


async def test_first_contact_creates_client_with_ai_on(db: AsyncSession, deps: Deps,
                                                       fakes: Fakes, clock: FixedClock) -> None:
    """A new lead is answered at once (the owner, 2026-12-05): she looks at her phone soon."""
    ch = await channel(db)

    message_id = await Inbox(deps).ingest(inbound(ch.id, clock))

    assert message_id is not None
    [client] = await all_rows(db, select(Client))
    assert (client.name, client.username, client.phone, client.ai_enabled) == (
        "Дима", "dima", "+380000000000", True)
    assert client.last_seen_at == clock.now()
    [identity] = await all_rows(db, select(ClientIdentity))
    assert (identity.external_id, identity.access_hash) == ("555", "hash-1")
    chat = await the_chat(db)
    assert chat.ai_enabled and chat.unread_count == 1 and chat.channel_id == ch.id
    message = await db.get(Message, message_id)
    assert message is not None
    assert (message.direction, message.author, message.kind, message.status, message.text) == (
        Direction.IN, Author.CLIENT, MessageKind.TEXT, MessageStatus.RECEIVED, "привет")
    [event] = await all_rows(db, select(ChatEvent))
    assert (event.kind, event.message_id, event.in_context) == (EventKind.MESSAGE_IN,
                                                                message_id, True)
    assert fakes.tasks.calls == [("phone_check", ch.persona_id, 20.0)]


async def test_a_client_of_one_persona_writing_to_another(db: AsyncSession, deps: Deps,
                                                         fakes: Fakes,
                                                         clock: FixedClock) -> None:
    """Every persona has her own clients (the owner, 2026-12-05): the same person writing to a
    second persona is a new client of hers, with an empty passport — what Марина learned about
    him never reaches Оля. The chat is answered by the persona of its channel."""
    marina_channel = await channel(db)
    olya = await make_persona(db, name="Оля", reply_delay_s=3, attention={"mode": "instant"})
    olya_channel = await make_channel(db, olya)
    inbox = Inbox(deps)
    await inbox.ingest(inbound(marina_channel.id, clock, external_id="1"))
    [marina_client] = await all_rows(db, select(Client))
    marina_client.passport = {"text": "Хочет инвестировать", "stage": "interested"}
    marina_client.notes = "заметка Марины"
    await db.flush()
    fakes.tasks.calls.clear()               # Марина's own phone check for the first message

    await inbox.ingest(inbound(olya_channel.id, clock, external_id="2"))

    clients = {c.persona_id: c for c in await all_rows(db, select(Client))}
    assert set(clients) == {marina_channel.persona_id, olya.id}
    olya_client = clients[olya.id]
    assert olya_client.id != marina_client.id
    assert (olya_client.name, olya_client.passport, olya_client.notes) == ("Дима", {}, "")
    chats = {c.channel_id: c for c in await all_rows(db, select(Chat))}
    assert chats[olya_channel.id].persona_id == olya.id
    assert chats[olya_channel.id].client_id == olya_client.id
    assert chats[marina_channel.id].client_id == marina_client.id
    assert chats[olya_channel.id].peer_access_hash == "hash-1"   # her account's view of him
    identities = await all_rows(db, select(ClientIdentity).order_by(ClientIdentity.id))
    assert [(i.persona_id, i.client_id, i.external_id) for i in identities] == [
        (marina_channel.persona_id, marina_client.id, "555"), (olya.id, olya_client.id, "555")]
    # Оля answers «Всегда сразу»: her own pause decides when.
    assert fakes.tasks.calls == [("reply", chats[olya_channel.id].id, 3.0)]
    olya.is_active = False                              # archived: stored, not answered
    await db.flush()
    await inbox.ingest(inbound(olya_channel.id, clock, external_id="3"))
    assert len(fakes.tasks.calls) == 1


async def test_ingest_is_idempotent(db: AsyncSession, deps: Deps, clock: FixedClock) -> None:
    ch = await channel(db)
    inbox = Inbox(deps)
    first = await inbox.ingest(inbound(ch.id, clock, external_id="7"))
    second = await inbox.ingest(inbound(ch.id, clock, external_id="7"))
    assert first is not None and second is None
    assert len(await all_rows(db, select(Message))) == 1
    assert (await the_chat(db)).unread_count == 1
    assert len(await all_rows(db, select(Client))) == 1


async def test_known_ids_are_the_stored_incoming_ids_of_this_person_and_channel(
        db: AsyncSession, deps: Deps, clock: FixedClock) -> None:
    """What the Telegram catch-up skips before downloading: only this person's incoming
    messages on this channel count (not another person's, not another account's)."""
    ch = await channel(db)
    other_channel = await make_channel(db, await make_persona(db, name="Оля"))
    other_person = Peer(external_id="999", name="Петя")
    inbox = Inbox(deps)
    await inbox.ingest(inbound(ch.id, clock, external_id="1"))
    await inbox.ingest(inbound(ch.id, clock, external_id="2"))
    await inbox.ingest(InboundMessage(channel_id=ch.id, peer=other_person, external_id="3",
                                      text="я", sent_at=clock.now()))
    await inbox.ingest(inbound(other_channel.id, clock, external_id="4"))
    chat = await the_chat_of(db, ch.id, PEER)
    db.add(Message(chat_id=chat.id, direction=Direction.OUT, author=Author.PERSONA,
                   kind=MessageKind.TEXT, text="ответ", status=MessageStatus.SENT,
                   external_id="5"))
    await db.flush()

    asked = ["1", "2", "3", "4", "5", "6"]
    assert await inbox.known(ch.id, PEER, asked) == {"1", "2"}
    assert await inbox.known(ch.id, other_person, asked) == {"3"}
    assert await inbox.known(other_channel.id, PEER, asked) == {"4"}
    assert await inbox.known(ch.id, PEER, []) == set()


async def the_chat_of(db: AsyncSession, channel_id: int, peer: Peer) -> Chat:
    return (await db.scalars(
        select(Chat).join(ClientIdentity, ClientIdentity.client_id == Chat.client_id)
        .where(Chat.channel_id == channel_id,
               ClientIdentity.external_id == peer.external_id))).one()


async def test_her_phone_check_is_queued_when_ai_is_on(db: AsyncSession, deps: Deps,
                                                       fakes: Fakes, clock: FixedClock) -> None:
    """She is a living person by default: not a reply, but a look at her phone soon
    (docs/attention.md; the check itself: tests/services/test_attention_check.py)."""
    ch = await channel(db)
    inbox = Inbox(deps)
    await inbox.ingest(inbound(ch.id, clock, external_id="1"))
    await inbox.ingest(inbound(ch.id, clock, external_id="2"))

    chat = await the_chat(db)
    assert fakes.tasks.calls == [("phone_check", ch.persona_id, 20.0)]
    assert chat.unread_count == 2


async def test_a_chat_waiting_for_an_operator_asks_for_no_check(db: AsyncSession, deps: Deps,
                                                               fakes: Fakes,
                                                               clock: FixedClock) -> None:
    """The AI gate (sim/domain/ai_gate.py): she is silent until «Оператор разобрался», which
    then wakes the chat itself (services/ai_switch)."""
    ch = await channel(db)
    inbox = Inbox(deps)
    await inbox.ingest(inbound(ch.id, clock, external_id="1"))
    fakes.tasks.calls.clear()               # the first message asked for her look
    chat = await the_chat(db)
    chat.needs_operator = True
    await db.flush()

    await inbox.ingest(inbound(ch.id, clock, external_id="2"))

    assert fakes.tasks.calls == []
    assert (await the_chat(db)).unread_count == 2


async def test_attachment_goes_to_the_library_and_is_understood(db: AsyncSession, deps: Deps,
                                                                fakes: Fakes,
                                                                clock: FixedClock) -> None:
    ch = await channel(db)
    photo = InboundAttachment(kind="photo", data=b"JPEG", mime="image/jpeg", width=800,
                              height=600)

    message_id = await Inbox(deps).ingest(inbound(ch.id, clock, text="смотри",
                                                  attachment=photo))

    message = await db.get(Message, message_id)
    assert message is not None and message.kind == MessageKind.PHOTO
    media = await db.get(MediaAsset, message.media_id)
    assert media is not None
    assert (media.source, media.kind, media.persona_id, media.understanding) == (
        MediaSource.INCOMING, MediaKind.PHOTO, None, UnderstandingStatus.PENDING)
    assert (media.width, media.height) == (800, 600)
    assert fakes.storage.files[media.storage_key] == b"JPEG"
    # Understood, and she looks at her phone: a new lead is answered at once.
    assert fakes.tasks.calls == [("understand", media.id), ("phone_check", ch.persona_id, 20.0)]


async def test_animated_sticker_is_not_understood(db: AsyncSession, deps: Deps, fakes: Fakes,
                                                  clock: FixedClock) -> None:
    ch = await channel(db)
    sticker = InboundAttachment(kind="sticker", data=b"TGS", mime="application/x-tgsticker")
    message_id = await Inbox(deps).ingest(inbound(ch.id, clock, text="", attachment=sticker))
    message = await db.get(Message, message_id)
    assert message is not None and message.kind == MessageKind.STICKER
    media = await db.get(MediaAsset, message.media_id)
    assert media is not None and media.understanding == UnderstandingStatus.SKIPPED
    assert fakes.tasks.calls == [("phone_check", ch.persona_id, 20.0)]     # nothing to understand


async def test_edit_and_delete_are_journaled(db: AsyncSession, deps: Deps,
                                             clock: FixedClock) -> None:
    ch = await channel(db)
    inbox = Inbox(deps)
    message_id = await inbox.ingest(inbound(ch.id, clock, external_id="9", text="привт"))

    await inbox.edited(ch.id, PEER, "9", "привет")
    await inbox.deleted(ch.id, ["9", "404"])
    await inbox.deleted(ch.id, ["9"])                         # repeated update: no second event

    message = await db.get(Message, message_id)
    assert message is not None and (await fresh(db, message)).text == "привет"
    events = await all_rows(db, select(ChatEvent).order_by(ChatEvent.id))
    assert [e.kind for e in events] == [EventKind.MESSAGE_IN, EventKind.MESSAGE_EDITED,
                                        EventKind.MESSAGE_DELETED]
    assert events[1].data == {"old": "привт", "new": "привет"}
    assert events[2].data["text"] == "привет" and events[2].data["direction"] == "in"


async def test_resolve_chat_reuses_the_client(db: AsyncSession, deps: Deps) -> None:
    ch = await channel(db)
    inbox = Inbox(deps)
    first = await inbox.resolve_chat(db, ch.id, PEER)
    second = await inbox.resolve_chat(db, ch.id, Peer(external_id="555", name="Другое имя"))
    assert first.id == second.id
    [client] = await all_rows(db, select(Client))
    assert client.name == "Дима"            # known data is never overwritten
