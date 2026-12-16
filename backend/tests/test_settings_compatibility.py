from common.config.loader import Settings


def test_an_environment_variable_is_not_a_configuration_source(monkeypatch):
    monkeypatch.setenv("REDIS_DEAD_LETTER_CHANNEL", "ambient:dead_letter")
    assert Settings().redis_dead_letter_channel == "delivery:dead_letter"


def test_explicit_configuration_selects_the_dead_letter_channel():
    assert (
        Settings(
            redis_dead_letter_channel="configured:dead_letter"
        ).redis_dead_letter_channel
        == "configured:dead_letter"
    )
