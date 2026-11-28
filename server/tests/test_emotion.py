import pytest

from desk_buddy.brain.emotion import DEFAULT_EMOTION, EMOTIONS, EmotionParser


def run(chunks):
    p = EmotionParser()
    out = "".join(p.feed(c) for c in chunks) + p.flush()
    return p.emotion, out


def test_leading_tag_is_stripped_and_reported():
    assert run(["[happy] Hi there."]) == ("happy", "Hi there.")


def test_tag_split_across_chunks():
    assert run(["[", "hap", "py]", " ", "Hi."]) == ("happy", "Hi.")


def test_leading_whitespace_before_tag():
    assert run(["\n [curious] Ooh."]) == ("curious", "Ooh.")


def test_tag_is_case_insensitive():
    assert run(["[Surprised] Wow."]) == ("surprised", "Wow.")


def test_missing_tag_is_neutral_and_text_passes_through():
    assert run(["Hello there."]) == (DEFAULT_EMOTION, "Hello there.")


def test_unknown_lead_tag_is_neutral_and_stripped():
    # Changed in M9 (it used to be kept): a tag CARL wasn't offered is never spoken.
    assert run(["[angry] Grr."]) == (DEFAULT_EMOTION, "Grr.")


def test_non_tag_brackets_are_kept():
    assert run(["[1] see above."]) == (DEFAULT_EMOTION, "[1] see above.")


def test_known_tags_mid_reply_are_removed():
    assert run(["[happy] Hi! [sad] Bye."]) == ("happy", "Hi!  Bye.")


def test_mid_reply_tag_split_across_chunks_is_removed():
    assert run(["[happy] Hi! [sur", "prised] Oh."]) == ("happy", "Hi!  Oh.")


def test_emotion_is_known_as_soon_as_the_tag_completes():
    p = EmotionParser()
    assert p.feed("[thin") == ""
    assert p.emotion is None
    p.feed("king] Hmm")
    assert p.emotion == "thinking"


def test_empty_reply_is_neutral():
    assert run([]) == (DEFAULT_EMOTION, "")


def test_lone_bracket_at_end_is_released_on_flush():
    assert run(["Hi ["]) == (DEFAULT_EMOTION, "Hi [")


def test_every_emotion_is_recognised():
    for e in EMOTIONS:
        assert run([f"[{e}] x"]) == (e, "x")


TEXT = "  [curious] Labs love water! [happy] They [1] swim. [odd] Really [sad]"


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 11])
def test_output_does_not_depend_on_chunking(size):
    chunks = [TEXT[i : i + size] for i in range(0, len(TEXT), size)]
    assert run(chunks) == run([TEXT])


# --- names from the expression library ---

LONG = "abcdefghijklmnopqrst"  # 20 letters: the longest a name can be
NAMES = ("neutral", "smug", LONG)


def run_with(names, chunks):
    p = EmotionParser(names)
    out = "".join(p.feed(c) for c in chunks) + p.flush()
    return p.emotion, out


def test_default_names_are_the_seven_built_ins():
    assert EmotionParser().names == EMOTIONS


def test_a_custom_name_is_recognised_and_stripped():
    assert run_with(NAMES, ["[smug] Heh."]) == ("smug", "Heh.")
    assert run_with(NAMES, ["[SMUG] Heh."]) == ("smug", "Heh.")


def test_a_built_in_left_out_of_the_list_is_an_unknown_lead_tag():
    assert run_with(NAMES, ["[happy] Hi."]) == (DEFAULT_EMOTION, "Hi.")


def test_only_listed_tags_are_stripped_mid_reply():
    assert run_with(NAMES, ["[smug] A [smug] b [happy] c."]) == ("smug", "A  b [happy] c.")


def test_a_twenty_letter_lead_tag_split_into_single_characters():
    text = f"[{LONG}] Long name."
    assert run_with(NAMES, list(text)) == (LONG, "Long name.")


def test_the_emotion_waits_for_a_twenty_letter_tag():
    p = EmotionParser(NAMES)
    assert p.feed("[" + LONG[:19]) == ""
    assert p.emotion is None
    assert p.feed(LONG[19:] + "] Hi") == "Hi"
    assert p.emotion == LONG


def test_a_twenty_letter_tag_mid_reply_split_across_deltas_is_removed():
    text = f"[smug] One. [{LONG}] Two."
    for size in (1, 2, 3, 7):
        chunks = [text[i : i + size] for i in range(0, len(text), size)]
        assert run_with(NAMES, chunks) == ("smug", "One.  Two.")


def test_a_twenty_letter_mid_reply_tag_is_held_back_until_decided():
    p = EmotionParser(NAMES)
    assert p.feed("[smug] Hi [" + LONG[:19]) == "Hi "
    assert p.feed(LONG[19:] + "] there") == " there"


@pytest.mark.parametrize(
    "chunks", [["[zzzzzzzzzzzzzzzzzzzz] Hi."], list("[zzzzzzzzzzzzzzzzzzzz] Hi.")]
)
def test_an_unknown_twenty_letter_lead_tag_is_stripped(chunks):
    assert run_with(NAMES, chunks) == (DEFAULT_EMOTION, "Hi.")


def test_an_unknown_lead_tag_split_across_deltas_is_stripped():
    assert run(["[an", "gr", "y]", " Grr."]) == (DEFAULT_EMOTION, "Grr.")


@pytest.mark.parametrize(
    "text",
    [
        "[a] One letter.",
        "[abcdefghijklmnopqrstu] Twenty-one letters.",
        "[no way] Two words.",
        "[42] A number.",
    ],
)
def test_lead_brackets_that_are_not_tag_shaped_are_kept(text):
    assert run([text]) == (DEFAULT_EMOTION, text)
    assert run(list(text)) == (DEFAULT_EMOTION, text)


@pytest.mark.parametrize("tag", ["[Angry]", "[ANGRY]", "[sMuG]"])
def test_a_mixed_case_unknown_lead_tag_is_stripped(tag):
    assert run([f"{tag} Grr."]) == (DEFAULT_EMOTION, "Grr.")
    assert run(list(f"{tag} Grr.")) == (DEFAULT_EMOTION, "Grr.")


def test_an_unknown_tag_after_the_lead_is_kept():
    assert run(["[happy] Hi [angry] there."]) == ("happy", "Hi [angry] there.")


def test_an_empty_or_invalid_name_list_falls_back_to_the_seven():
    assert EmotionParser([]).names == EMOTIONS
    assert EmotionParser(["x", "a b", "9z"]).names == EMOTIONS
    assert EmotionParser(["Smug", "smug", "neutral"]).names == ("smug", "neutral")


CUSTOM_TEXT = f"  [{LONG}] Labs [smug] love [{LONG[:10]} water! [happy] [odd] Really [smug]"


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 11, 23])
def test_custom_names_output_does_not_depend_on_chunking(size):
    chunks = [CUSTOM_TEXT[i : i + size] for i in range(0, len(CUSTOM_TEXT), size)]
    assert run_with(NAMES, chunks) == run_with(NAMES, [CUSTOM_TEXT])
