import os

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel


def build_chat_model(cfg: dict) -> BaseChatModel:
    """Build a chat model from config (ADR-0001): provider, model and endpoint are never hard-coded.

    cfg keys: model, provider (any init_chat_model provider, e.g. "openai"), optional base_url,
    optional api_key_env (name of the env var holding the key; local servers ignore the key).
    """
    api_key = os.environ[cfg["api_key_env"]] if "api_key_env" in cfg else "not-needed"  # KeyError = unset key, fail fast
    kwargs = {"base_url": cfg["base_url"]} if "base_url" in cfg else {}
    return init_chat_model(
        cfg["model"], model_provider=cfg["provider"], api_key=api_key, temperature=0, **kwargs
    )
