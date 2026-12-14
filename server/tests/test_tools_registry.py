import logging

import pytest

from desk_buddy.tools.registry import Tool, ToolError, ToolImage, ToolOutcome, ToolRegistry

SCHEMA = {
    "type": "object",
    "properties": {"word": {"type": "string"}},
    "required": ["word"],
    "additionalProperties": False,
}


def echo(word: str) -> str:
    return f"echo {word}"


def fails(word: str) -> str:
    raise ToolError("no such word")


def crashes(word: str) -> str:
    raise RuntimeError("disk on fire")


def registry(*funcs):
    return ToolRegistry(Tool(f.__name__, "desc", SCHEMA, f) for f in funcs)


def test_schemas_are_strict_api_tool_definitions():
    assert registry(echo).schemas() == [
        {"name": "echo", "description": "desc", "input_schema": SCHEMA, "strict": True}
    ]


def test_run_calls_the_function_with_its_arguments():
    outcome = registry(echo).run("echo", {"word": "hi"})
    assert (outcome.text, outcome.is_error) == ("echo hi", False)


def test_tool_error_message_goes_back_to_claude():
    outcome = registry(fails).run("fails", {"word": "x"})
    assert (outcome.text, outcome.is_error) == ("no such word", True)


def test_unexpected_exception_is_an_error_result_not_a_crash(caplog):
    caplog.set_level(logging.ERROR)
    outcome = registry(crashes).run("crashes", {"word": "x"})
    assert outcome.is_error
    assert "disk on fire" not in outcome.text  # internals stay in the log
    assert "disk on fire" in caplog.text


def test_unknown_tool_is_an_error_result():
    outcome = registry(echo).run("nope", {})
    assert outcome.is_error


def test_bad_arguments_are_an_error_result():
    assert registry(echo).run("echo", {"wrong": 1}).is_error


def test_duplicate_names_are_rejected():
    with pytest.raises(ValueError):
        registry(echo, echo)


def test_empty_registry_is_falsy():
    assert not ToolRegistry()
    assert registry(echo)


def test_every_call_is_logged(caplog):
    caplog.set_level(logging.INFO, logger="desk_buddy.tools.registry")
    registry(echo).run("echo", {"word": "hi"})
    assert "Tool echo -> echo hi" in caplog.messages


def test_type_error_inside_a_tool_is_a_crash_not_bad_arguments(caplog):
    def buggy(word: str) -> str:
        return word + 1  # TypeError from the tool's own code

    caplog.set_level(logging.ERROR)
    outcome = registry(buggy).run("buggy", {"word": "x"})
    assert outcome == ToolOutcome("The tool failed unexpectedly.", is_error=True)
    assert "crashed" in caplog.text


def test_long_results_are_not_logged_in_full(caplog):
    secret = "my private note " * 20

    def read(word: str) -> str:
        return secret

    caplog.set_level(logging.DEBUG, logger="desk_buddy.tools.registry")
    assert registry(read).run("read", {"word": "x"}).text == secret
    assert "Tool read -> my private note" in caplog.text
    assert secret not in caplog.text
    assert all(len(m) < 120 for m in caplog.messages)


def test_bad_arguments_log_keys_not_values(caplog):
    caplog.set_level(logging.DEBUG, logger="desk_buddy.tools.registry")
    assert registry(echo).run("echo", {"wrong": "private words"}).is_error
    assert "wrong" in caplog.text
    assert "private words" not in caplog.text


# --- Pictures (the camera's look) ---

NO_INPUTS = {"type": "object", "properties": {}, "additionalProperties": False}
PICTURE = ToolImage("image/jpeg", b"\xff\xd8jpeg")


def _picture_tool(returned):
    return ToolRegistry([Tool("look", "desc", NO_INPUTS, lambda: returned)])


def test_a_tool_may_return_text_with_a_picture(caplog):
    caplog.set_level(logging.INFO, logger="desk_buddy.tools.registry")
    outcome = _picture_tool(("Here it is.", PICTURE)).run("look", {})
    assert outcome == ToolOutcome("Here it is.", image=PICTURE)
    assert "Tool look -> Here it is. [picture]" in caplog.text
    assert "jpeg" not in caplog.text


def test_a_tool_may_return_a_picture_alone():
    assert _picture_tool(PICTURE).run("look", {}) == ToolOutcome("", image=PICTURE)


def test_a_plain_result_has_no_picture():
    assert registry(echo).run("echo", {"word": "hi"}).image is None


@pytest.mark.parametrize(
    "returned", [("a", "b"), (PICTURE, "text"), ("a", PICTURE, "c"), (42, PICTURE), (None, PICTURE)]
)
def test_a_tuple_that_isnt_text_and_a_picture_is_a_failure(returned, caplog):
    outcome = _picture_tool(returned).run("look", {})
    assert outcome.is_error and outcome.image is None
    assert outcome.text == "The tool failed unexpectedly."
