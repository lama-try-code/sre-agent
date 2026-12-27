import os

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel

# A small model can generate without end (seen: 2 minutes for one reply), which no deadline between calls
# can stop. Real replies are about 100 tokens; a cut-off one is unreadable and gets retried.
MAX_REPLY_TOKENS = 1024
REQUEST_TIMEOUT_S = 120  # a hung endpoint; long enough to load a model


def build_chat_model(cfg: dict) -> BaseChatModel:
    """Build a chat model from config (ADR-0001): provider, model and endpoint are never hard-coded.

    cfg keys: model, provider (any init_chat_model provider, e.g. "openai"), optional base_url, optional max_tokens and
    reasoning_effort ("none" turns thinking off, which otherwise uses up the reply),
    optional api_key_env (name of the env var holding the key; local servers ignore the key).
    """
    api_key = os.environ[cfg["api_key_env"]] if "api_key_env" in cfg else "not-needed"  # KeyError = unset key, fail fast
    kwargs = {"base_url": cfg["base_url"]} if "base_url" in cfg else {}
    if "reasoning_effort" in cfg:
        kwargs["reasoning_effort"] = cfg["reasoning_effort"]
    return init_chat_model(
        cfg["model"], model_provider=cfg["provider"], api_key=api_key, temperature=0, max_tokens=cfg.get("max_tokens", MAX_REPLY_TOKENS),
        timeout=REQUEST_TIMEOUT_S, max_retries=0, **kwargs
    )
