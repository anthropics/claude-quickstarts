import stat
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from anthropic.types import TextBlockParam
from streamlit.testing.v1 import AppTest

from computer_use_demo.streamlit import (
    INTERRUPT_TEXT,
    Sender,
    maybe_add_interruption_blocks,
    save_to_storage,
)


@pytest.fixture
def streamlit_app():
    return AppTest.from_file("computer_use_demo/streamlit.py")


def test_streamlit(streamlit_app: AppTest):
    streamlit_app.run()
    streamlit_app.text_input[1].set_value("sk-ant-0000000000000").run()
    with mock.patch("computer_use_demo.loop.sampling_loop") as patch:
        streamlit_app.chat_input[0].set_value("Hello").run()
        assert patch.called
        assert patch.call_args.kwargs["messages"] == [
            {
                "role": Sender.USER,
                "content": [TextBlockParam(text="Hello", type="text")],
            }
        ]
        assert not streamlit_app.exception


@pytest.mark.parametrize("old_key", [None, "sk-ant-old"])
def test_key_file_is_private_before_the_key_is_in_it(
    tmp_path: Path, old_key: str | None
):
    """A process stopped between the write and the chmod would leave the key
    readable by the other users of the machine."""
    key_file = tmp_path / "api_key"
    if old_key:
        key_file.write_text(old_key)
        key_file.chmod(0o644)
    chmod = Path.chmod
    contents_at_chmod = []

    def spy(path: Path, mode: int) -> None:
        contents_at_chmod.append(path.read_text())
        chmod(path, mode)

    with (
        mock.patch("computer_use_demo.streamlit.CONFIG_DIR", tmp_path),
        mock.patch.object(Path, "chmod", spy),
    ):
        save_to_storage("api_key", "sk-ant-new")

    assert "sk-ant-new" not in contents_at_chmod
    assert key_file.read_text() == "sk-ant-new"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600


def test_key_is_saved_when_chmod_is_refused(tmp_path: Path):
    """On a shared folder the file can belong to another user: the key is
    saved all the same, and the error is shown."""
    with (
        mock.patch("computer_use_demo.streamlit.CONFIG_DIR", tmp_path),
        mock.patch.object(Path, "chmod", side_effect=PermissionError("refused")),
        mock.patch("computer_use_demo.streamlit.st") as st,
    ):
        save_to_storage("api_key", "sk-ant-new")

    assert (tmp_path / "api_key").read_text() == "sk-ant-new"
    st.write.assert_called_once_with("Debug: Error saving api_key: refused")


@pytest.mark.parametrize(
    ("model", "expected_modes"),
    [
        # Undated alias of an extended-only model: adaptive must not be offered.
        ("claude-sonnet-4-5", ["off", "extended"]),
        # Adaptive-only models: the manual thinking budget must not be offered.
        ("claude-opus-4-7", ["adaptive", "off"]),
        ("claude-opus-4-8", ["adaptive", "off"]),
        # Bedrock form of a known family resolves to that family's config.
        ("anthropic.claude-sonnet-4-5-20250929-v1:0", ["off", "extended"]),
        # Unknown model: every mode is selectable, defaulting to off.
        ("some-unknown-model", ["off", "adaptive", "extended"]),
    ],
)
def test_thinking_modes_follow_selected_model(
    streamlit_app: AppTest, model: str, expected_modes: list[str]
):
    streamlit_app.run()
    streamlit_app.text_input[0].set_value(model).run()
    thinking_radios = [r for r in streamlit_app.radio if r.label == "Thinking"]
    assert len(thinking_radios) == 1
    assert list(thinking_radios[0].options) == [m.capitalize() for m in expected_modes]
    assert streamlit_app.session_state["thinking_mode"] == expected_modes[0]
    assert not streamlit_app.exception


def test_interruption_blocks_keep_toolset_name():
    """Healing an interrupted turn must stamp toolset_name on the results of
    toolset member calls and leave it off plain tool calls, or the next
    request is rejected."""
    state = SimpleNamespace(
        in_sampling_loop=True,
        tools={},
        messages=[
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Clicking, then listing files."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "left_click",
                        "input": {"coordinate": [1, 2]},
                        "toolset_name": "computer",
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_2",
                        "name": "bash",
                        "input": {"command": "ls"},
                    },
                ],
            }
        ],
    )
    with mock.patch("computer_use_demo.streamlit.st.session_state", state):
        blocks = maybe_add_interruption_blocks()

    member, plain, text = blocks
    assert member["tool_use_id"] == "toolu_1"
    assert member["is_error"] is True
    assert member["toolset_name"] == "computer"
    assert plain["tool_use_id"] == "toolu_2"
    assert "toolset_name" not in plain
    assert text == {"type": "text", "text": INTERRUPT_TEXT}
    assert set(state.tools) == {"toolu_1", "toolu_2"}
