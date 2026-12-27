from sre_agent.model import MAX_REPLY_TOKENS, build_chat_model


def test_every_reply_has_a_length_cap():
    model = build_chat_model({"model": "m", "provider": "openai", "base_url": "http://127.0.0.1:1/v1"})

    assert model.max_tokens == MAX_REPLY_TOKENS
