"""The live checks, against fake clients built from real ``pyrogram.types``."""
import asyncio
import json
from typing import cast

import pytest
from pymongo import WriteConcern
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import ConfigurationError, OperationFailure, ServerSelectionTimeoutError
from pyrogram import raw
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import (
    AccessTokenExpired,
    AccessTokenInvalid,
    ApiIdInvalid,
    BotMethodInvalid,
    ChatAdminRequired,
    ConnectionApiIdInvalid,
    FloodPremiumWait,
    FloodWait,
    MessageIdInvalid,
    PeerIdInvalid,
    Unauthorized,
    UserNotParticipant,
)
from pyrogram.types import Chat, ChatMember, ChatPrivileges, User

from Thunder.utils import preflight

CHANNEL = -1001234567890


class FakeChat:
    def __init__(self, type_name):
        self.type = type(type_name, (), {"name": type_name})()


def chat_member(status, *, type_name=None, can_post=True, can_delete=True):
    privileges = None
    if status == ChatMemberStatus.ADMINISTRATOR:
        privileges = ChatPrivileges(
            can_post_messages=can_post, can_delete_messages=can_delete)
    return ChatMember(
        status=status,
        chat=cast(Chat, FakeChat(type_name)) if type_name else None,
        privileges=privileges,
    )


class FakeClient:
    def __init__(self, *, me=None, member_result=None, messages_error=None,
                 me_error=None, member_error=None, chat_result=None):
        self._me = me or User(id=1, first_name="Thunder", username="thunder_bot", is_bot=True)
        self._member_result = member_result
        self._messages_error = messages_error
        self._me_error = me_error
        self._member_error = member_error
        self._chat_result = chat_result
        self.message_calls = []
        self.sleep_thresholds = []
        self._resolved_peer = None

    async def get_me(self):
        if self._me_error:
            raise self._me_error
        return self._me

    async def get_chat_member(self, chat_id, user_id):
        if self._member_error:
            raise self._member_error
        if isinstance(self._member_result, Exception):
            raise self._member_result
        return self._member_result

    async def resolve_peer(self, chat_id):
        self._resolved_peer = chat_id
        return raw.types.InputPeerChannel(channel_id=abs(chat_id), access_hash=1)

    async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
        self.message_calls.append((self._resolved_peer, [m.id for m in getattr(rpc, "id", [])]))
        self.sleep_thresholds.append(sleep_threshold)
        if self._messages_error:
            raise self._messages_error
        return raw.types.messages.ChannelMessages(
            pts=1, count=0, messages=[], chats=[], topics=[], users=[])

    async def get_users(self, user_id):
        return self._me

    async def get_chat(self, chat_id):
        return self._chat_result if self._chat_result is not None else object()


async def test_token_ok_names_the_bot():
    results = await preflight.check_bot_token(FakeClient())
    assert results[0][0] == preflight.OK
    assert "@thunder_bot" in results[0][1]


async def test_boot_token_check_reuses_client_me_without_a_live_probe():
    class ReusingClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.me = self._me
            self.live_calls = 0

        async def get_me(self):
            self.live_calls += 1
            raise AssertionError("reuse_me must not call get_me")

    client = ReusingClient()
    results = await preflight.check_bot_token(client, reuse_me=True)
    assert results[0][0] == preflight.OK
    assert "@thunder_bot" in results[0][1]
    assert client.live_calls == 0


async def test_default_token_check_still_probes_live():
    class CountingClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.me = self._me
            self.live_calls = 0

        async def get_me(self):
            self.live_calls += 1
            return self._me

    client = CountingClient()
    results = await preflight.check_bot_token(client)
    assert results[0][0] == preflight.OK
    assert client.live_calls == 1


async def test_reuse_me_falls_back_to_live_call_for_fakes_without_me():
    results = await preflight.check_bot_token(FakeClient(), reuse_me=True)
    assert results[0][0] == preflight.OK


@pytest.mark.parametrize(
    "error_cls",
    [AccessTokenInvalid, AccessTokenExpired, Unauthorized],
    ids=["invalid", "expired", "unauthorized"],
)
async def test_rejected_token_fails_and_names_the_variable(error_cls):
    results = await preflight.check_bot_token(FakeClient(me_error=error_cls()))
    status, text = results[0]
    assert status == preflight.FAIL
    assert "BOT_TOKEN" in text
    assert "BotFather" in text, "tell the operator where to get a new token"


@pytest.mark.parametrize("error_cls", [ApiIdInvalid, ConnectionApiIdInvalid])
async def test_rejected_api_credentials_fail_with_api_guidance(error_cls):
    results = await preflight.check_bot_token(FakeClient(me_error=error_cls()))
    status, text = results[0]
    assert status == preflight.FAIL
    assert "API_ID/API_HASH" in text
    assert "BotFather" not in text


async def test_unrelated_bad_request_is_not_reported_as_rejected_token():
    results = await preflight.check_bot_token(FakeClient(me_error=BotMethodInvalid()))
    status, text = results[0]
    assert status == preflight.FAIL
    assert "could not be verified" in text
    assert "BotFather" not in text


def test_token_rejected_message_names_the_env_line():
    text = preflight.token_rejected_message("MULTI_TOKEN1")
    assert "MULTI_TOKEN1" in text
    assert "rejected" in text
    assert "BotFather" in text, "tell the operator where to get a new token"


async def test_a_throttled_start_is_a_warning_not_a_failure():
    results = await preflight.check_bot_token(FakeClient(me_error=FloodWait(value=37)))
    status, text = results[0]
    assert status == preflight.WARN
    assert "37" in text, "the wait should be quoted so the operator can judge it"


@pytest.mark.parametrize(
    "error",
    [
        FloodPremiumWait(value=37),
        FloodWait(value=None),
        FloodWait(value="[420 FLOOD_WAIT_X]"),
    ],
    ids=["premium-kind", "no-value", "unparsed-value"],
)
async def test_any_flood_kind_still_reports_a_throttle(error):
    """These used to fall through: a sibling class, or a value _describe could not parse."""
    results = await preflight.check_bot_token(FakeClient(me_error=error))
    status, text = results[0]
    assert status == preflight.WARN
    assert "wait" in text


async def test_a_connection_error_only_warns():
    results = await preflight.check_bot_token(FakeClient(me_error=OSError("unreachable")))
    assert results[0][0] == preflight.WARN


async def test_a_telegram_server_error_only_warns():
    from pyrogram.errors import InternalServerError, RpcCallFail

    for error in (RpcCallFail(), InternalServerError()):
        results = await preflight.check_bot_token(FakeClient(me_error=error))
        assert results[0][0] == preflight.WARN


async def test_admin_that_can_post_passes():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert [r[0] for r in results] == [preflight.OK]


async def test_admin_without_post_permission_fails():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR, can_post=False))
    results = await preflight.check_storage_channel(client, CHANNEL)
    status, text = results[0]
    assert status == preflight.FAIL
    assert "Post messages" in text, "name the Telegram switch, not just the failure"


async def test_plain_member_fails_and_says_why():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.MEMBER))
    results = await preflight.check_storage_channel(client, CHANNEL)
    status, text = results[0]
    assert status == preflight.FAIL
    assert "not an administrator" in text


async def test_not_a_member_is_distinct_from_lacking_rights():
    client = FakeClient(member_error=UserNotParticipant())
    results = await preflight.check_storage_channel(client, CHANNEL)
    status, text = results[0]
    assert status == preflight.FAIL
    assert "not a member" in text
    assert "Make it an admin" not in text


async def test_owner_status_is_accepted():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.OWNER))
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert results[0][0] == preflight.OK


async def test_a_bot_cannot_use_get_history_so_the_probe_reads_an_id():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_storage_channel(client, CHANNEL, sample_message_id=123015)
    assert client.message_calls == [(CHANNEL, [123015])]
    assert client.sleep_thresholds == [0], "a raw invoke must surface flood waits"
    assert any(status == preflight.OK for status, _text in results)


async def test_membership_check_runs_before_the_sample_lookup_resolves():
    class OrderedClient(FakeClient):
        def __init__(self):
            super().__init__(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
            self.member_called = asyncio.Event()

        async def get_chat_member(self, chat_id, user_id):
            self.member_called.set()
            return await super().get_chat_member(chat_id, user_id)

    client = OrderedClient()

    async def sample():
        await asyncio.wait_for(client.member_called.wait(), timeout=1)
        return 77

    results = await preflight.check_storage_channel(client, CHANNEL, asyncio.create_task(sample()))
    assert results[0][0] == preflight.OK
    assert client.message_calls == [(CHANNEL, [77])]


async def test_early_channel_failure_does_not_await_the_sample_lookup():
    class UnawaitedProbe:
        def __init__(self):
            self.awaited = False

        def __await__(self):
            self.awaited = True
            yield from ()
            return 5

    probe = UnawaitedProbe()
    client = FakeClient(member_error=UserNotParticipant())
    results = await preflight.check_storage_channel(client, CHANNEL, probe)
    assert results[0][0] == preflight.FAIL
    assert probe.awaited is False


async def test_early_async_channel_failure_does_not_cancel_sample_task():
    sample_started = asyncio.Event()
    sample_finished = asyncio.Event()
    sample_cancelled = False

    async def slow_sample():
        nonlocal sample_cancelled
        sample_started.set()
        try:
            await asyncio.sleep(0.05)
            return 77
        except asyncio.CancelledError:
            sample_cancelled = True
            raise
        finally:
            sample_finished.set()

    class AsyncFailingClient(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            await sample_started.wait()
            raise UserNotParticipant()

    sample_task = asyncio.create_task(slow_sample())
    results = await preflight.check_storage_channel(AsyncFailingClient(), CHANNEL, sample_task)
    assert results[0][0] == preflight.FAIL
    assert not sample_task.cancelled()
    assert await sample_task == 77
    assert sample_finished.is_set()
    assert sample_cancelled is False


async def test_an_invalid_sample_message_id_still_confirms_read_access():
    client = FakeClient(
        member_result=chat_member(ChatMemberStatus.ADMINISTRATOR),
        messages_error=MessageIdInvalid(),
    )
    results = await preflight.check_storage_channel(client, CHANNEL, 123)
    assert any(status == preflight.OK for status, _text in results)


async def test_unreadable_history_fails():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR),
                        messages_error=ChatAdminRequired())
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert results[0][0] == preflight.FAIL
    assert "404" in results[0][1], "say what the user would see"


async def test_a_delete_permission_warning_still_confirms_link_access():
    client = FakeClient(member_result=chat_member(
        ChatMemberStatus.ADMINISTRATOR, can_delete=False
    ))
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert any(status == preflight.WARN for status, _text in results)
    assert any(status == preflight.OK for status, _text in results)
    assert await preflight.storage_channel_problem(client, CHANNEL) is None


async def test_definite_storage_problem_uses_the_failure_text(monkeypatch):
    async def results(*args, **kwargs):
        return [(preflight.WARN, "warning"), (preflight.FAIL, "definite failure")]

    monkeypatch.setattr(preflight, "check_storage_channel", results)
    assert await preflight.storage_channel_problem(object(), CHANNEL) == "definite failure"


async def test_an_inconclusive_storage_probe_is_not_reported_as_healthy():
    client = FakeClient(member_error=OSError("timeout"))
    with pytest.raises(preflight.InconclusiveProbe):
        await preflight.storage_channel_problem(client, CHANNEL)


async def test_a_missing_channel_is_named_as_such():
    client = FakeClient(member_error=PeerIdInvalid())
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert results[0][0] == preflight.FAIL
    assert "no such channel" in results[0][1]


async def test_a_supergroup_storage_channel_is_not_failed_for_can_post_messages():
    supergroup_admin = chat_member(
        ChatMemberStatus.ADMINISTRATOR, type_name="SUPERGROUP", can_post=False)
    client = FakeClient(member_result=supergroup_admin)
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert any(status == preflight.OK for status, _text in results), (
        "a supergroup admin must not be told to enable a non-existent setting"
    )
    assert not any("Post messages" in text for _s, text in results), (
        "do not advise a switch that does not exist for supergroups"
    )


async def test_a_parser_shaped_supergroup_admin_is_accepted():
    """ChatMember._parse omits chat for administrators."""
    member = chat_member(ChatMemberStatus.ADMINISTRATOR, can_post=False)
    assert member.chat is None
    client = FakeClient(member_result=member, chat_result=FakeChat("SUPERGROUP"))
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert any(status == preflight.OK for status, _text in results)


async def test_a_parser_shaped_broadcast_admin_without_post_right_fails():
    member = chat_member(ChatMemberStatus.ADMINISTRATOR, can_post=False)
    client = FakeClient(member_result=member, chat_result=FakeChat("CHANNEL"))
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert results[0][0] == preflight.FAIL


async def test_a_parser_shaped_supergroup_secondary_is_accepted():
    member = chat_member(ChatMemberStatus.ADMINISTRATOR, can_post=False)
    client = FakeClient(member_result=member, chat_result=FakeChat("SUPERGROUP"))
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)
    assert any(status == preflight.OK for status, _text in results)


async def test_a_broadcast_channel_without_post_right_still_fails():
    channel_admin = chat_member(
        ChatMemberStatus.ADMINISTRATOR, type_name="CHANNEL", can_post=False)
    client = FakeClient(member_result=channel_admin)
    results = await preflight.check_storage_channel(client, CHANNEL)
    assert results[0][0] == preflight.FAIL


@pytest.mark.parametrize("type_name", ["CHANNEL", "MONOFORUM", "COMMUNITY"])
def test_broadcast_types_are_matched_by_name_not_enum_member(type_name):
    """Forum type names differ across builds."""
    admin = chat_member(
        ChatMemberStatus.ADMINISTRATOR, type_name=type_name, can_post=False)
    assert preflight._is_broadcast_channel(admin) is True


def test_a_supergroup_is_not_a_broadcast_channel():
    admin = chat_member(ChatMemberStatus.ADMINISTRATOR, type_name="SUPERGROUP")
    assert preflight._is_broadcast_channel(admin) is False


async def test_missing_owner_id_warns_with_where_to_get_it():
    results = await preflight.check_owner(FakeClient(), 0)
    status, text = results[0]
    assert status == preflight.WARN
    assert "userinfobot" in text


async def test_an_unresolvable_owner_does_not_stop_startup():
    """Fresh bots cannot resolve users yet; numeric owner IDs remain valid."""
    class Unresolvable(FakeClient):
        async def get_users(self, user_id):
            raise PeerIdInvalid()

    results = await preflight.check_owner(Unresolvable(), 123456)
    status, text = results[0]
    assert status == preflight.WARN, "a valid owner id must not fail startup"
    assert "message the bot once" in text


# -- force channel (optional) ----------------------------------------------------

async def test_force_channel_member_check_failure_warns_but_never_fails():
    class NoMemberList(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            raise ChatAdminRequired()

    results = await preflight.check_force_channel(NoMemberList(), CHANNEL)
    status, text = results[0]
    assert status == preflight.WARN, "an optional feature must never FAIL startup"
    assert "ChatAdminRequired" in text, "name the check that failed, not a generic result"
    assert "readable" not in text, "do not claim the channel was readable"


async def test_force_channel_checks_run_concurrently():
    both_started = asyncio.Event()
    release = asyncio.Event()

    class ConcurrentClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.active = 0
            self.peak = 0

        async def _wait(self):
            self.active += 1
            self.peak = max(self.peak, self.active)
            if self.active == 2:
                both_started.set()
            await release.wait()
            self.active -= 1

        async def get_chat(self, chat_id):
            await self._wait()
            return object()

        async def get_chat_member(self, chat_id, user_id):
            await self._wait()
            return chat_member(ChatMemberStatus.MEMBER)

    client = ConcurrentClient()
    task = asyncio.create_task(preflight.check_force_channel(client, CHANNEL))
    await asyncio.wait_for(both_started.wait(), timeout=1)
    release.set()
    results = await task
    assert client.peak == 2
    assert results[0][0] == preflight.OK


async def test_force_channel_member_check_fires_when_chat_check_fails():
    class FailingChatClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.member_calls = 0

        async def get_chat(self, chat_id):
            raise PeerIdInvalid()

        async def get_chat_member(self, chat_id, user_id):
            self.member_calls += 1
            return chat_member(ChatMemberStatus.MEMBER)

    client = FailingChatClient()
    results = await preflight.check_force_channel(client, CHANNEL)
    assert client.member_calls == 1
    assert results[0][0] == preflight.WARN
    assert "FORCE_CHANNEL_ID" in results[0][1]


async def test_force_channel_chat_warning_wins_over_member_failure():
    class FailingBothClient(FakeClient):
        async def get_chat(self, chat_id):
            raise PeerIdInvalid()

        async def get_chat_member(self, chat_id, user_id):
            raise UserNotParticipant()

    results = await preflight.check_force_channel(FailingBothClient(), CHANNEL)
    assert results[0] == (
        preflight.WARN,
        preflight.MSG_PREFLIGHT_FORCE_INACCESSIBLE.format(channel_id=CHANNEL),
    )


@pytest.mark.parametrize("status", [ChatMemberStatus.LEFT, ChatMemberStatus.BANNED])
async def test_force_channel_rejects_left_and_banned_bot(status):
    client = FakeClient(member_result=chat_member(status))
    results = await preflight.check_force_channel(client, CHANNEL)
    assert results == [
        (preflight.WARN, preflight.MSG_PREFLIGHT_FORCE_NOT_MEMBER.format(channel_id=CHANNEL))
    ]


async def test_force_channel_cancellation_is_not_reported_as_a_warning():
    started = asyncio.Event()

    class BlockingClient(FakeClient):
        async def get_chat(self, chat_id):
            started.set()
            await asyncio.Event().wait()

        async def get_chat_member(self, chat_id, user_id):
            await asyncio.Event().wait()

    task = asyncio.create_task(preflight.check_force_channel(BlockingClient(), CHANNEL))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_secondary_client_not_in_channel_fails_and_names_the_key():
    client = FakeClient(member_error=UserNotParticipant())
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)
    status, text = results[0]
    assert status == preflight.FAIL
    assert "MULTI_TOKEN1" in text
    assert "config.env" in text, "always offer the delete-the-line exit"


async def test_secondary_client_holds_the_same_bar_as_the_primary():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.MEMBER))
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN2", CHANNEL)
    assert results[0][0] == preflight.FAIL


async def test_a_token_from_the_wrong_bot_is_caught_by_its_id():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_secondary_client(
        client, "MULTI_TOKEN3", CHANNEL, expected_bot_id=999)
    status, text = results[0]
    assert status == preflight.FAIL
    assert "MULTI_TOKEN3" in text
    assert "wrong bot" in text


async def test_a_matching_token_id_passes():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_secondary_client(
        client, "MULTI_TOKEN1", CHANNEL, expected_bot_id=1)
    assert results[0][0] == preflight.OK


async def test_boot_secondary_check_reuses_client_me_without_a_live_probe():
    class ReusingClient(FakeClient):
        def __init__(self):
            super().__init__(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
            self.me = self._me
            self.live_calls = 0

        async def get_me(self):
            self.live_calls += 1
            raise AssertionError("reuse_me must not call get_me")

    client = ReusingClient()
    results = await preflight.check_secondary_client(
        client, "MULTI_TOKEN1", CHANNEL, expected_bot_id=1, reuse_me=True)
    assert results[0][0] == preflight.OK
    assert client.live_calls == 0


async def test_secondary_reuse_me_falls_back_to_live_call_for_fakes():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_secondary_client(
        client, "MULTI_TOKEN1", CHANNEL, expected_bot_id=1, reuse_me=True)
    assert results[0][0] == preflight.OK


async def test_secondary_client_uses_sample_message_id():
    client = FakeClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_secondary_client(
        client, "MULTI_TOKEN1", CHANNEL, sample_message_id=456)
    assert client.message_calls == [(CHANNEL, [456])]
    assert results[0][0] == preflight.OK


async def test_secondary_client_tolerates_invalid_sample_message_id():
    client = FakeClient(
        member_result=chat_member(ChatMemberStatus.ADMINISTRATOR),
        messages_error=MessageIdInvalid(),
    )
    results = await preflight.check_secondary_client(
        client, "MULTI_TOKEN1", CHANNEL, sample_message_id=456)
    assert client.message_calls == [(CHANNEL, [456])]
    assert results[0][0] == preflight.OK


async def test_secondary_member_and_history_checks_overlap():
    history_started = asyncio.Event()

    class OverlapClient(FakeClient):
        def __init__(self):
            super().__init__(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
            self.overlapped = False

        async def get_chat_member(self, chat_id, user_id):
            try:
                await asyncio.wait_for(history_started.wait(), timeout=0.5)
                self.overlapped = True
            except TimeoutError:
                pass
            return await super().get_chat_member(chat_id, user_id)

        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            history_started.set()
            return await super().invoke(rpc, sleep_threshold)

    client = OverlapClient()
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)
    assert client.overlapped
    assert results[0][0] == preflight.OK


@pytest.mark.parametrize(
    ("error", "status"),
    [(UserNotParticipant(), preflight.FAIL), (OSError("timeout"), preflight.WARN)],
    ids=["not-participant", "transient"],
)
async def test_secondary_member_failure_makes_no_history_call(monkeypatch, error, status):
    class NoHistoryClient(FakeClient):
        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            raise AssertionError("a decisive member result must not call history")

    created = []
    real_create_task = asyncio.create_task

    def recording_create_task(coro, *args, **kwargs):
        created.append(getattr(coro, "__qualname__", ""))
        return real_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(preflight.asyncio, "create_task", recording_create_task)
    client = NoHistoryClient(member_error=error)
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)
    assert len(results) == 1
    assert results[0][0] == status
    assert any("fetch_member" in name for name in created)
    assert not any("read_history" in name for name in created)


async def test_secondary_member_failure_cancels_blocked_history():
    history_started = asyncio.Event()

    class BlockedHistoryClient(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            await asyncio.wait_for(history_started.wait(), timeout=0.5)
            return chat_member(ChatMemberStatus.MEMBER)

        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            history_started.set()
            await asyncio.Event().wait()

    results = await asyncio.wait_for(
        preflight.check_secondary_client(BlockedHistoryClient(), "MULTI_TOKEN1", CHANNEL),
        timeout=2,
    )
    assert results[0][0] == preflight.FAIL
    assert "not an administrator" in results[0][1]


@pytest.mark.parametrize(
    ("error", "status", "fragment"),
    [
        (ChatAdminRequired(), preflight.FAIL, "cannot read BIN_CHANNEL"),
        (OSError("timeout"), preflight.WARN, "history read could not be checked"),
        (TypeError("bad call"), preflight.WARN, "check itself failed"),
    ],
    ids=["definite", "transient", "misuse"],
)
async def test_secondary_history_failures_keep_their_classification(error, status, fragment):
    class HistoryErrorClient(FakeClient):
        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            raise error

    client = HistoryErrorClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)
    assert len(results) == 1
    assert results[0][0] == status
    assert fragment in results[0][1]


async def test_secondary_check_outer_cancellation_propagates():
    started = asyncio.Event()

    class BlockingHistoryClient(FakeClient):
        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            started.set()
            await asyncio.Event().wait()

    client = BlockingHistoryClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    task = asyncio.create_task(
        preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)


async def test_secondary_history_cancelled_error_propagates():
    class CancellingHistoryClient(FakeClient):
        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
            raise asyncio.CancelledError

    client = CancellingHistoryClient(member_result=chat_member(ChatMemberStatus.ADMINISTRATOR))
    with pytest.raises(asyncio.CancelledError):
        await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)


@pytest.mark.parametrize(
    "error_cls",
    [Unauthorized, AccessTokenInvalid, AccessTokenExpired],
    ids=["unauthorized", "invalid", "expired"],
)
async def test_a_rejected_secondary_token_fails_and_names_the_key(error_cls):
    client = FakeClient(me_error=error_cls())
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN9", CHANNEL)
    status, text = results[0]
    assert status == preflight.FAIL, "Telegram's token rejection is not transient"
    assert "MULTI_TOKEN9" in text
    assert "BotFather" in text, "give the operator the same fix as the primary token"


@pytest.mark.parametrize(
    ("error", "expected_seconds"),
    [
        (FloodWait(value=12), "12"),
        (FloodPremiumWait(value=37), "37"),
        (FloodWait(value=None), str(preflight.flood_wait_seconds(FloodWait(value=None)))),
    ],
    ids=["flood-wait", "premium-kind", "no-value"],
)
async def test_a_throttled_secondary_token_is_still_only_a_warning(error, expected_seconds):
    client = FakeClient(me_error=error)
    results = await preflight.check_secondary_client(client, "MULTI_TOKEN1", CHANNEL)
    status, text = results[0]
    assert status == preflight.WARN
    assert expected_seconds in text


def test_token_id_is_read_from_the_prefix():
    assert preflight.token_bot_id("123456789:AAH-secret") == 123456789
    assert preflight.token_bot_id("not-a-token") is None
    assert preflight.token_bot_id("") is None
    assert preflight.token_bot_id("²:secret") is None
    assert preflight.token_bot_id("1" * 5000 + ":secret") is None


class FakeDatabase:
    def __init__(self, *, ping_error=None, write_error=None):
        self._ping_error = ping_error
        self._write_error = write_error

    async def ping(self):
        if self._ping_error:
            raise self._ping_error
        return {"ok": 1}

    async def verify_writable(self):
        if self._write_error:
            raise self._write_error
        return None


async def test_database_ok():
    results = await preflight.check_database(FakeDatabase())
    assert results[0][0] == preflight.OK


class PreflightCollection:
    """In-memory _preflight collection recording marker lifecycle."""

    def __init__(
        self, *, write_concern=None, insert_error=None, on_insert=None, on_delete=None, delete_error=None
    ):
        self.write_concern = write_concern or WriteConcern(w=0)
        self.docs: dict[str, object] = {}
        self.inserted: list[str] = []
        self.deleted: list[str] = []
        self._insert_error = insert_error
        self._on_insert = on_insert
        self._on_delete = on_delete
        self._delete_error = delete_error

    def with_options(self, *, write_concern):
        self.write_concern = write_concern
        return self

    async def insert_one(self, document):
        if self._insert_error is not None:
            raise self._insert_error
        self.docs[document["_id"]] = document
        self.inserted.append(document["_id"])
        if self._on_insert is not None:
            await self._on_insert(document)

    async def delete_one(self, filter_):
        if self._on_delete is not None:
            await self._on_delete(filter_)
        if self._delete_error is not None:
            raise self._delete_error
        marker_id = filter_["_id"]
        self.deleted.append(marker_id)
        self.docs.pop(marker_id, None)

    async def drop(self):
        raise AssertionError("verify_writable must not drop the collection")


def preflight_database(collection):
    from Thunder.utils.database import Database

    database = Database.__new__(Database)
    database.preflight_col = cast(AsyncCollection, collection)
    return database


async def test_probe_acknowledges_and_cleans_marker():
    collection = PreflightCollection()

    await preflight_database(collection).verify_writable()

    assert collection.write_concern.acknowledged
    assert collection.inserted == collection.deleted
    assert collection.docs == {}


async def test_probe_preserves_majority_concern():
    majority = WriteConcern(w="majority")
    collection = PreflightCollection(write_concern=majority)

    await preflight_database(collection).verify_writable()

    assert collection.write_concern == majority
    assert collection.inserted == collection.deleted


async def test_overlapping_probes_keep_all_markers():
    collection = PreflightCollection()
    both_inserted = asyncio.Event()
    both_deleting = asyncio.Event()
    insert_count = 0
    delete_count = 0
    seen_at_delete = []

    async def on_insert(_document):
        nonlocal insert_count
        insert_count += 1
        if insert_count == 2:
            both_inserted.set()
        await both_inserted.wait()

    async def on_delete(_filter):
        nonlocal delete_count
        delete_count += 1
        seen_at_delete.append(set(collection.docs))
        if delete_count == 2:
            both_deleting.set()
        await both_deleting.wait()

    collection._on_insert = on_insert
    collection._on_delete = on_delete
    database = preflight_database(collection)

    await asyncio.gather(database.verify_writable(), database.verify_writable())

    assert len(seen_at_delete) == 2
    assert all(len(markers) == 2 for markers in seen_at_delete), seen_at_delete
    assert collection.docs == {}


async def test_foreign_preflight_marker_survives():
    collection = PreflightCollection()
    collection.docs["preflight:other-instance"] = {"_id": "preflight:other-instance"}

    await preflight_database(collection).verify_writable()

    assert set(collection.docs) == {"preflight:other-instance"}


async def test_read_only_error_is_not_masked_by_cleanup():
    error = OperationFailure("not authorized", code=13)
    collection = PreflightCollection(
        insert_error=error,
        delete_error=OperationFailure("not authorized", code=13),
    )

    with pytest.raises(OperationFailure) as raised:
        await preflight_database(collection).verify_writable()
    assert raised.value.code == 13
    assert collection.deleted == []
    assert collection.docs == {}


async def test_cancelled_probe_deletes_marker():
    collection = PreflightCollection()

    async def cancel_insert(_document):
        raise asyncio.CancelledError

    collection._on_insert = cancel_insert
    with pytest.raises(asyncio.CancelledError):
        await preflight_database(collection).verify_writable()

    assert collection.deleted == collection.inserted
    assert collection.docs == {}


async def test_delete_failure_does_not_fail_probe():
    collection = PreflightCollection(delete_error=OperationFailure("network", code=89))

    await preflight_database(collection).verify_writable()

    assert len(collection.inserted) == 1
    assert collection.deleted == []
    assert len(collection.docs) == 1


async def test_unreachable_database_warns_because_it_may_be_a_blip():
    results = await preflight.check_database(FakeDatabase(ping_error=ServerSelectionTimeoutError()))
    assert results[0][0] == preflight.WARN


def test_check_timeout_outlasts_the_database_csot_bound():
    """The driver's classified timeout must fire first so its guidance is reachable."""
    from Thunder.utils.timeouts import DB_OPERATION_TIMEOUT_SECONDS

    assert preflight.CHECK_TIMEOUT_SECONDS > DB_OPERATION_TIMEOUT_SECONDS


async def test_a_csot_timeout_is_a_transient_warning_not_a_login_failure():
    from pymongo.errors import ExecutionTimeout, NetworkTimeout

    for error in (ExecutionTimeout("ping timed out", 50), NetworkTimeout("read timed out")):
        status, text = (await preflight.check_database(FakeDatabase(ping_error=error)))[0]
        assert status == preflight.WARN, type(error).__name__
        assert "did not answer in time" in text
        assert "login" not in text.lower()
        assert type(error).__name__ not in text


def test_csot_timeouts_are_described_and_classified_as_transient():
    from pymongo.errors import ExecutionTimeout, NetworkTimeout

    for error in (ExecutionTimeout("ping timed out", 50), NetworkTimeout("read timed out")):
        assert preflight._describe(error) == "the database did not answer in time"
        assert preflight.is_transient(error)


def test_asyncio_timeout_is_described_without_a_class_name():
    assert preflight._describe(TimeoutError()) == "the database did not answer in time"
    assert preflight._describe(TimeoutError(), "Telegram") == "Telegram did not answer in time"


async def test_a_telegram_timeout_is_not_reported_as_a_database_failure():
    client = FakeClient(me_error=TimeoutError())
    status, text = (await preflight.check_bot_token(client))[0]
    assert status == preflight.WARN
    assert "Telegram did not answer" in text
    assert "database" not in text


async def test_a_wait_for_timeout_is_a_transient_db_warning():
    results = await preflight.check_database(FakeDatabase(ping_error=TimeoutError()))
    status, text = results[0]
    assert status == preflight.WARN
    assert "did not answer in time" in text
    assert "TimeoutError" not in text


async def test_rejected_login_fails_with_the_escaping_hint():
    results = await preflight.check_database(FakeDatabase(ping_error=OperationFailure("auth", code=18)))
    status, text = results[0]
    assert status == preflight.FAIL
    assert "%40" in text, "special characters in a password must be escaped"


async def test_non_auth_operation_failure_is_not_reported_as_rejected_login():
    results = await preflight.check_database(
        FakeDatabase(ping_error=OperationFailure("authentication failed", code=8000))
    )
    status, text = results[0]
    assert status == preflight.FAIL
    assert "code 8000" in text
    assert "rejected the login" not in text
    assert "%40" not in text


async def test_transient_dns_configuration_error_warns():
    results = await preflight.check_database(
        FakeDatabase(ping_error=ConfigurationError("The DNS query name does not exist: NXDOMAIN"))
    )
    status, text = results[0]
    assert status == preflight.WARN
    assert "DNS lookup failed" in text


async def test_dns_exception_cause_configuration_error_warns():
    dns_exc_mod = pytest.importorskip("dns.exception")
    err = ConfigurationError("resolver failed")
    err.__cause__ = dns_exc_mod.DNSException("temporary failure")
    results = await preflight.check_database(FakeDatabase(ping_error=err))
    assert results[0][0] == preflight.WARN
    assert "DNS lookup failed" in results[0][1]


@pytest.mark.parametrize(
    "message",
    [
        "Invalid URI scheme",
        "Invalid SRV host: dns.evil.example",
        "Invalid timeout option",
    ],
)
async def test_malformed_configuration_error_still_fails(message):
    results = await preflight.check_database(
        FakeDatabase(ping_error=ConfigurationError(message))
    )
    assert results[0][0] == preflight.FAIL
    assert "malformed" in results[0][1]


async def test_a_read_only_user_fails_even_though_ping_worked():
    results = await preflight.check_database(FakeDatabase(write_error=OperationFailure("denied", code=13)))
    status, text = results[0]
    assert status == preflight.FAIL
    assert "cannot write" in text


async def test_channel_check_runs_alongside_independent_checks(monkeypatch):
    from Thunder.vars import Var

    shortener_started = asyncio.Event()
    release_shortener = asyncio.Event()
    channel_started = asyncio.Event()

    async def slow_shortener(*args, **kwargs):
        shortener_started.set()
        await release_shortener.wait()
        return []

    async def channel(*args, **kwargs):
        channel_started.set()
        return []

    async def quick(*args, **kwargs):
        return []

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "sample_message_id", quick)
    monkeypatch.setattr(preflight, "check_bot_token", quick)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_database", quick)
    monkeypatch.setattr(preflight, "check_shortener", slow_shortener)
    monkeypatch.setattr(preflight, "check_storage_channel", channel)
    task = asyncio.create_task(preflight.verify_configuration(preflight.Report()))
    await shortener_started.wait()
    await asyncio.sleep(0)
    assert channel_started.is_set()
    release_shortener.set()
    await task


async def test_cancelling_verification_also_cancels_the_sample_message_lookup(monkeypatch):
    from Thunder.vars import Var

    sample_cancelled = asyncio.Event()

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    async def quick(*args, **kwargs):
        return []

    async def sample_lookup(database):
        try:
            await asyncio.Event().wait()
        finally:
            sample_cancelled.set()

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "sample_message_id", sample_lookup)
    monkeypatch.setattr(preflight, "check_bot_token", blocked)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_database", quick)
    monkeypatch.setattr(preflight, "check_shortener", quick)
    monkeypatch.setattr(preflight, "check_storage_channel", quick)
    task = asyncio.create_task(preflight.verify_configuration(preflight.Report()))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sample_cancelled.is_set()


async def test_cancelling_verification_during_the_sample_lookup_grace_propagates(monkeypatch):
    from Thunder.vars import Var

    sample_started = asyncio.Event()
    grace_started = asyncio.Event()

    async def quick(*args, **kwargs):
        return []

    async def sample_lookup(database):
        sample_started.set()
        await asyncio.Event().wait()

    def mark_grace(report):
        grace_started.set()

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "sample_message_id", sample_lookup)
    monkeypatch.setattr(preflight, "check_bot_token", quick)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_database", quick)
    monkeypatch.setattr(preflight, "check_shortener", quick)
    monkeypatch.setattr(preflight, "check_storage_channel", quick)
    monkeypatch.setattr(preflight, "add_host_drift_warnings", mark_grace)

    task = asyncio.create_task(preflight.verify_configuration(preflight.Report()))
    await sample_started.wait()
    await grace_started.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_verification_propagates_a_cancelled_check_instead_of_warning(monkeypatch):
    from Thunder.vars import Var

    async def quick(*args, **kwargs):
        return []

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "sample_message_id", quick)
    monkeypatch.setattr(preflight, "check_bot_token", cancelled)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_database", quick)
    monkeypatch.setattr(preflight, "check_shortener", quick)
    monkeypatch.setattr(preflight, "check_storage_channel", quick)
    with pytest.raises(asyncio.CancelledError):
        await preflight.verify_configuration(preflight.Report())


async def test_prewarm_starts_all_checks_immediately(monkeypatch):
    started = set()
    release = asyncio.Event()

    async def blocking(name, result):
        started.add(name)
        await release.wait()
        return result

    async def fake_database(database):
        return await blocking("database", [(preflight.OK, "db")])

    async def fake_sample(database):
        return await blocking("sample", 5)

    async def fake_shortener(enabled, site, key):
        return await blocking("shortener", [(preflight.OK, "short")])

    monkeypatch.setattr(preflight, "check_database", fake_database)
    monkeypatch.setattr(preflight, "sample_message_id", fake_sample)
    monkeypatch.setattr(preflight, "check_shortener", fake_shortener)
    prewarm = preflight.Prewarm(object(), True, "site", "key")
    await asyncio.sleep(0)
    assert started == {"database", "sample", "shortener"}
    release.set()
    await asyncio.sleep(0)
    await prewarm.aclose()


async def test_prewarm_aclose_cancels_pending_checks(monkeypatch):
    cancelled = []

    async def blocking(name):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(name)

    async def fake_database(database):
        await blocking("database")

    async def fake_sample(database):
        await blocking("sample")

    async def fake_shortener(enabled, site, key):
        await blocking("shortener")

    monkeypatch.setattr(preflight, "check_database", fake_database)
    monkeypatch.setattr(preflight, "sample_message_id", fake_sample)
    monkeypatch.setattr(preflight, "check_shortener", fake_shortener)
    prewarm = preflight.Prewarm(object(), False, "", "")
    await asyncio.sleep(0)
    await prewarm.aclose()
    assert sorted(cancelled) == ["database", "sample", "shortener"]
    assert all(task.done() and task.cancelled() for task in prewarm.tasks)


async def test_verification_consumes_prewarm_results_without_rerunning_checks(monkeypatch):
    from Thunder.vars import Var

    calls = {"database": 0, "sample": 0, "shortener": 0}

    async def fake_database(database):
        calls["database"] += 1
        return [(preflight.OK, "database ok")]

    async def fake_sample(database):
        calls["sample"] += 1
        return 5

    async def fake_shortener(enabled, site, key):
        calls["shortener"] += 1
        return [(preflight.OK, "shortener ok")]

    async def quick(*args, **kwargs):
        return []

    async def channel(*args, **kwargs):
        return [(preflight.OK, "channel ok")]

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "check_database", fake_database)
    monkeypatch.setattr(preflight, "sample_message_id", fake_sample)
    monkeypatch.setattr(preflight, "check_shortener", fake_shortener)
    monkeypatch.setattr(preflight, "check_bot_token", quick)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_storage_channel", channel)
    prewarm = preflight.Prewarm(object(), True, "site", "key")
    report = preflight.Report()
    await preflight.verify_configuration(report, prewarm=prewarm)
    assert calls == {"database": 1, "sample": 1, "shortener": 1}
    texts = [text for _status, text in report.results]
    assert "database ok" in texts
    assert "shortener ok" not in texts, "optional probe is consumed post-bind"
    assert "channel ok" in texts
    results = await preflight.collect_shortener_prewarm(prewarm, report)
    assert results == [(preflight.OK, "shortener ok")]
    assert "shortener ok" in [text for _status, text in report.results]


async def test_prewarmed_shortener_does_not_block_verification(monkeypatch):
    from Thunder.vars import Var

    shortener_started = asyncio.Event()
    release_shortener = asyncio.Event()

    async def slow_shortener(*args):
        shortener_started.set()
        await release_shortener.wait()
        return [(preflight.OK, "shortener ok")]

    async def quick(*args, **kwargs):
        return []

    async def channel(*args, **kwargs):
        return []

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "check_database", quick)
    monkeypatch.setattr(preflight, "sample_message_id", quick)
    monkeypatch.setattr(preflight, "check_shortener", slow_shortener)
    monkeypatch.setattr(preflight, "check_bot_token", quick)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_storage_channel", channel)
    prewarm = preflight.Prewarm(object(), True, "site", "key")
    await shortener_started.wait()
    report = preflight.Report()
    await asyncio.wait_for(preflight.verify_configuration(report, prewarm=prewarm), timeout=1)
    assert not prewarm.shortener_task.done(), "verification must not wait for the shortener"
    release_shortener.set()
    results = await preflight.collect_shortener_prewarm(prewarm, report)
    assert results == [(preflight.OK, "shortener ok")]
    assert "shortener ok" in [text for _status, text in report.results]


async def test_normal_early_return_lets_the_sample_lookup_finish(monkeypatch):
    from Thunder.vars import Var

    sample_done = asyncio.Event()

    async def sample_lookup(database):
        await asyncio.sleep(0.01)
        sample_done.set()
        return 1

    async def quick(*args, **kwargs):
        return []

    async def failing_channel(*args, **kwargs):
        return [(preflight.FAIL, "not a member")]

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", 0)
    monkeypatch.setattr(preflight, "sample_message_id", sample_lookup)
    monkeypatch.setattr(preflight, "check_bot_token", quick)
    monkeypatch.setattr(preflight, "check_owner", quick)
    monkeypatch.setattr(preflight, "check_database", quick)
    monkeypatch.setattr(preflight, "check_shortener", quick)
    monkeypatch.setattr(preflight, "check_storage_channel", failing_channel)
    report = preflight.Report()
    await preflight.verify_configuration(report)
    assert sample_done.is_set(), "normal early return must not cancel the DB lookup"
    assert report.failures


# -- report rendering -----------------------------------------------------------

def test_success_is_one_line():
    report = preflight.Report()
    for _ in range(14):
        report.add(preflight.OK, "checked")
    rendered = report.render()
    assert rendered.count("✓") == 1, "a wall of ticks hides the one failure"
    assert "14 checks: 14 passed" in rendered


def test_a_failure_block_never_exceeds_five_lines():
    report = preflight.Report()
    report.add(preflight.FAIL, "✖ BOT_TOKEN: Telegram rejected this token.\n"
                               "  line two\n  line three\n  line four\n  line five\n  line six")
    report.add(preflight.OK, "fine")
    rendered = report.render()
    assert rendered.count("✖") >= 1
    failure_block = rendered.split(preflight.HEADER, 1)[1].split("   ✖ The bot did not start", 1)[0]
    assert len([line for line in failure_block.splitlines() if line.strip()]) <= 5


def test_failures_are_not_hidden_by_passing_checks():
    report = preflight.Report()
    report.add(preflight.OK, "fine")
    report.add(preflight.FAIL, "✖ BROKEN: something")
    rendered = report.render()
    assert "BROKEN" in rendered
    assert "14 checks" not in rendered


def test_verbose_shows_the_passing_checks():
    report = preflight.Report()
    report.add(preflight.OK, "channel fine")
    report.add(preflight.FAIL, "✖ BROKEN: something")
    assert "channel fine" in report.render(verbose=True)


def test_a_secret_is_never_rendered():
    report = preflight.Report()
    uri = "mongodb://user:secret@host/db"
    report.add(preflight.FAIL, f"✖ something about {preflight._describe(OperationFailure(uri, code=8000))}")
    rendered = report.render()
    assert "secret" not in rendered
    assert uri not in rendered


def test_a_password_in_a_driver_error_is_not_repeated():
    leaky = OperationFailure("auth failed for mongodb://user:secret@host/db", code=8000)
    described = preflight._describe(leaky)
    assert "secret" not in described
    assert "mongodb://" not in described


def test_corrections_are_summarised_without_values():
    report = preflight.Report()
    report.add(preflight.OK, "fine")
    rendered = report.render(corrections=["BOT_TOKEN", "HAS_SSL"])
    assert "BOT_TOKEN, HAS_SSL" in rendered
    assert "sk-" not in rendered


def test_statuses_are_tallied_through_add_and_extend():
    report = preflight.Report()
    report.add(preflight.OK, "one")
    report.extend([(preflight.WARN, "two"), (preflight.FAIL, "three"), (preflight.OK, "four")])
    assert [r[1] for r in report.passed] == ["one", "four"]
    assert [r[1] for r in report.warnings] == ["two"]
    assert [r[1] for r in report.failures] == ["three"]
    assert len(report.results) == 4
    assert "4 checks:" in report.render()


def test_diagnostic_footer_does_not_claim_the_bot_did_not_start():
    report = preflight.Report()
    report.add(preflight.FAIL, "✖ BROKEN: something")
    rendered = report.render(diagnostic=True)
    assert "did not start" not in rendered
    assert "Fix them, then restart to apply" in rendered


def test_startup_footer_is_unchanged_without_diagnostic():
    report = preflight.Report()
    report.add(preflight.FAIL, "✖ BROKEN: something")
    rendered = report.render()
    assert "The bot did not start" in rendered
    assert "restart to apply" not in rendered


# -- the public-URL probe -------------------------------------------------------

class FakeContent:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self._chunks:
            yield chunk


class FakeResponse:
    def __init__(self, status=200, *, payload=None, error=None, body_is_json=True, chunks=None):
        self.status = status
        self._payload = payload
        self._error = error
        self._json = body_is_json
        if chunks is not None:
            self.content = FakeContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        if self._error:
            raise self._error
        return self._payload


class FakeHTTPSession:
    def __init__(self, response):
        self._response = response
        self.requested = []

    def get(self, url, **kwargs):
        self.requested.append(url)
        self.last_kwargs = kwargs
        if isinstance(self._response, BaseException):
            raise self._response
        return self._response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def install_http(monkeypatch, response):
    session = FakeHTTPSession(response)
    monkeypatch.setattr(preflight.aiohttp, "ClientSession", lambda *a, **k: session)
    return session


async def test_the_probe_asks_the_status_endpoint(monkeypatch):
    session = install_http(monkeypatch, FakeResponse(payload={"server": {}}))
    await preflight.check_public_url("https://bot.example.com")
    assert session.requested == ["https://bot.example.com/status"]


async def test_a_trailing_slash_does_not_double_up(monkeypatch):
    session = install_http(monkeypatch, FakeResponse(payload={"server": {}}))
    await preflight.check_public_url("https://bot.example.com///")
    assert session.requested == ["https://bot.example.com/status"]
    assert session.last_kwargs == {"allow_redirects": False}


async def test_a_healthy_url_passes(monkeypatch):
    install_http(monkeypatch, FakeResponse(payload={"server": {"status": "ready"}}))
    results = await preflight.check_public_url("https://bot.example.com")
    assert results[0][0] == preflight.OK


async def test_the_probe_accepts_the_expected_bot_identity(monkeypatch):
    install_http(monkeypatch, FakeResponse(payload={
        "server": {"status": "ready"},
        "telegram_bot": {"username": "@Thunder_Bot"},
    }))
    results = await preflight.check_public_url("https://bot.example.com", "thunder_bot")
    assert results[0][0] == preflight.OK


@pytest.mark.parametrize("payload", [
    {"server": {}, "telegram_bot": {"username": "@another_bot"}},
    {"server": {}},
    {"server": "not an object"},
])
async def test_the_probe_rejects_a_foreign_or_unidentified_bot(monkeypatch, payload):
    install_http(monkeypatch, FakeResponse(payload=payload))
    results = await preflight.check_public_url("https://bot.example.com", "thunder_bot")
    assert results[0][0] == preflight.WARN
    assert "another service" in results[0][1].lower()


async def test_a_non_200_is_reported_with_its_status(monkeypatch):
    install_http(monkeypatch, FakeResponse(status=502))
    results = await preflight.check_public_url("https://bot.example.com")
    status, text = results[0]
    assert status == preflight.WARN
    assert "502" in text


async def test_an_unreachable_host_is_a_warning_not_a_failure(monkeypatch):
    """Some proxies block self-requests; that must not stop boot."""
    install_http(monkeypatch, aiohttp_connect_error())
    results = await preflight.check_public_url("https://bot.example.com")
    status, text = results[0]
    assert status == preflight.WARN
    assert "could not be reached" in text


def aiohttp_connect_error():
    import aiohttp
    from aiohttp.client_reqrep import ConnectionKey
    return aiohttp.ClientConnectorDNSError(
        connection_key=ConnectionKey(
            host="bot.example.com", port=443, is_ssl=True, ssl=True,
            proxy=None, proxy_auth=None, proxy_headers_hash=None),
        os_error=OSError("Name or service not known"),
    )


async def test_a_non_json_reply_is_not_described_as_unreachable(monkeypatch):
    """A proxy login page is not a connection failure."""
    import aiohttp
    from aiohttp.client_reqrep import RequestInfo
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    install_http(monkeypatch, FakeResponse(
        error=aiohttp.ContentTypeError(
            request_info=RequestInfo(
                url=URL("https://bot.example.com"), method="GET",
                headers=CIMultiDictProxy(CIMultiDict())),
            history=(), headers=None)))
    results = await preflight.check_public_url("https://bot.example.com")
    status, text = results[0]
    assert status == preflight.WARN
    assert "could not be reached" not in text
    assert "non-JSON" in text


async def test_json_from_another_service_is_caught(monkeypatch):
    install_http(monkeypatch, FakeResponse(payload={"message": "welcome to nginx"}))
    results = await preflight.check_public_url("https://bot.example.com")
    status, text = results[0]
    assert status == preflight.WARN
    assert "another service is probably bound" in text.lower()


async def test_a_json_array_is_caught(monkeypatch):
    install_http(monkeypatch, FakeResponse(payload=["not", "a", "dict"]))
    results = await preflight.check_public_url("https://bot.example.com")
    assert results[0][0] == preflight.WARN


async def test_status_body_at_limit_passes_and_over_limit_warns(monkeypatch):
    prefix = b'{"server":{},"pad":"'
    suffix = b'"}'
    exact = prefix + b"a" * (64 * 1024 - len(prefix) - len(suffix)) + suffix
    assert len(exact) == 64 * 1024
    install_http(monkeypatch, FakeResponse(chunks=[exact[:32768], exact[32768:]]))
    ok_results = await preflight.check_public_url("https://bot.example.com")
    assert ok_results[0][0] == preflight.OK

    oversized = prefix + b"a" * (64 * 1024 + 1 - len(prefix) - len(suffix)) + suffix
    assert len(oversized) == 64 * 1024 + 1
    install_http(monkeypatch, FakeResponse(chunks=[oversized[:32768], oversized[32768:]]))
    warn_results = await preflight.check_public_url("https://bot.example.com")
    assert warn_results[0][0] == preflight.WARN
    assert "larger than 65536 bytes" in warn_results[0][1]
    assert "ValueError" not in warn_results[0][1]
    assert "could not be reached" not in warn_results[0][1]


async def test_invalid_json_body_is_reported_as_non_json(monkeypatch):
    install_http(monkeypatch, FakeResponse(chunks=[b"{not json"]))
    results = await preflight.check_public_url("https://bot.example.com")
    status, text = results[0]
    assert status == preflight.WARN
    assert "non-JSON" in text
    assert "could not be reached" not in text


async def test_json_decode_error_from_response_json_warns(monkeypatch):
    install_http(monkeypatch, FakeResponse(error=json.JSONDecodeError("bad", "{", 0)))
    results = await preflight.check_public_url("https://bot.example.com")
    status, text = results[0]
    assert status == preflight.WARN
    assert "non-JSON" in text


# -- the shortener probe ---------------------------------------------------------

async def test_the_shortener_is_skipped_when_off(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the shortener must not be called when it is off")

    monkeypatch.setattr(preflight, "_timed", boom)
    assert await preflight.check_shortener(False, "", "") == []


async def test_shortening_on_without_credentials_warns(monkeypatch):
    real = await preflight.check_shortener(True, "", "key")
    assert real[0][0] == preflight.WARN
    missing_site = await preflight.check_shortener(True, "cutt.ly", "")
    assert missing_site[0][0] == preflight.WARN


async def test_a_working_provider_passes(monkeypatch):
    import Thunder.utils.shortener as shortener

    async def fake_shorten(url, *, cached):
        return "https://cutt.ly/abc123"

    monkeypatch.setattr(shortener, "shorten", fake_shorten)
    results = await preflight.check_shortener(True, "cutt.ly", "key")
    assert results[0][0] == preflight.OK
    assert "cutt.ly" in results[0][1]


async def test_a_provider_returning_the_link_unchanged_warns(monkeypatch):
    """The original URL signals provider failure."""
    import Thunder.utils.shortener as shortener

    async def fake_shorten(url, *, cached):
        return url

    monkeypatch.setattr(shortener, "shorten", fake_shorten)
    results = await preflight.check_shortener(True, "cutt.ly", "key")
    status, text = results[0]
    assert status == preflight.WARN
    assert "unchanged" in text


async def test_an_empty_result_warns(monkeypatch):
    import Thunder.utils.shortener as shortener

    async def fake_shorten(url, *, cached):
        return ""

    monkeypatch.setattr(shortener, "shorten", fake_shorten)
    results = await preflight.check_shortener(True, "cutt.ly", "key")
    assert results[0][0] == preflight.WARN


async def test_a_provider_timeout_names_the_provider_not_the_database(monkeypatch):
    import Thunder.utils.shortener as shortener

    async def fake_shorten(url, *, cached):
        raise TimeoutError

    monkeypatch.setattr(shortener, "shorten", fake_shorten)
    results = await preflight.check_shortener(True, "cutt.ly", "key")
    status, text = results[0]
    assert status == preflight.WARN
    assert "the provider did not answer in time" in text
    assert "database" not in text


async def test_a_provider_error_warns_rather_than_failing_startup(monkeypatch):
    import Thunder.utils.shortener as shortener

    async def fake_shorten(url, *, cached):
        raise RuntimeError("provider down")

    monkeypatch.setattr(shortener, "shorten", fake_shorten)
    results = await preflight.check_shortener(True, "cutt.ly", "key")
    assert results[0][0] == preflight.WARN


async def test_shortener_displays_host_only(monkeypatch):
    import Thunder.utils.shortener as shortener

    async def fake_shorten(url, *, cached):
        return "https://cutt.ly/abc123"

    monkeypatch.setattr(shortener, "shorten", fake_shorten)
    results = await preflight.check_shortener(True, "https://cutt.ly/api/path?api_key=secret", "key")
    status, text = results[0]
    assert status == preflight.OK
    assert "cutt.ly" in text
    assert "/api/path" not in text
    assert "secret" not in text
    assert "https://" not in text


@pytest.mark.parametrize(
    "site",
    [
        "linkvertise.com",
        "https://sub.linkvertise.net/path?token=sec",
        "  https://linkvertise.com  ",
        "https://linkvertise.com\\path",
    ],
)
async def test_linkvertise_warns_without_live_check(monkeypatch, site):
    import Thunder.utils.shortener as shortener

    async def boom(url, *, cached):
        raise AssertionError("Linkvertise must not be checked live")

    monkeypatch.setattr(shortener, "shorten", boom)
    results = await preflight.check_shortener(True, site, "key")
    status, text = results[0]
    assert status == preflight.WARN
    assert "cannot be verified live" in text
    assert "/path" not in text
    assert "sec" not in text
    assert "https://" not in text
