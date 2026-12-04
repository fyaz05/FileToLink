"""get_messages returns a bare Message for one id and a list for several."""
from pyrogram.types import Message

from Thunder.utils.file_properties import as_messages, first_message


def message(message_id):
    return Message(id=message_id)


def test_first_message_passes_a_single_message_through():
    msg = message(1)
    assert first_message(msg) is msg


def test_first_message_takes_the_first_of_a_list():
    first, second = message(1), message(2)
    assert first_message([first, second]) is first
    assert first_message([None, second]) is second


def test_first_message_is_none_without_a_message():
    assert first_message([]) is None
    assert first_message(None) is None


def test_as_messages_wraps_a_single_message():
    msg = message(1)
    assert as_messages(msg) == [msg]


def test_as_messages_keeps_a_list_and_drops_non_messages():
    first, second = message(1), message(2)
    assert as_messages([first, None, second]) == [first, second]
    assert as_messages([]) == []
    assert as_messages(None) == []
