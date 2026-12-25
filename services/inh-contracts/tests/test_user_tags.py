"""Rules for the tags a caller puts on a conversation turn (#449)."""

import pytest

from inh_contracts.conversation import clean_user_tags, user_tag_key


def test_tags_are_trimmed_and_deduplicated_ignoring_case() -> None:
    assert clean_user_tags([" Billing ", "billing", "Q3 plan"]) == ["Billing", "Q3 plan"]
    assert user_tag_key(" Q3 Plan ") == "q3 plan"


def test_case_is_ignored_for_every_script_and_a_stored_tag_is_a_valid_filter() -> None:
    assert user_tag_key("ΟΣ") == user_tag_key("οσ") == user_tag_key("ος")
    assert user_tag_key("STRASSE") == user_tag_key("straße")
    stored = user_tag_key(clean_user_tags(["İ" * 32])[0])
    assert [user_tag_key(t) for t in clean_user_tags([stored])] == [stored]


def test_limits_apply_after_trimming_and_deduplication() -> None:
    assert len(clean_user_tags([f"t{i}" for i in range(10)] + ["T0"])) == 10
    assert clean_user_tags([" " + "x" * 64 + " "]) == ["x" * 64]


@pytest.mark.parametrize(
    ("tags", "message"),
    [
        ([f"secret{i}" for i in range(11)], "at most 10 tags"),
        (["secret" * 11], "at most 64 characters"),
        (["secret", "  "], "empty"),
        (["secret\x00"], "control characters"),
        (["\tsecret\n"], "control characters"),
        (["İ" * 64], "at most 64 characters"),
    ],
)
def test_invalid_tags_are_rejected_without_repeating_them(tags: list[str], message: str) -> None:
    with pytest.raises(ValueError, match=message) as exc:
        clean_user_tags(tags)
    assert "secret" not in str(exc.value)
