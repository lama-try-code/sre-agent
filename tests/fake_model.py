from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted AIMessages in order. LangChain's fake models raise on bind_tools, so ignore it."""

    def bind_tools(self, tools, **kwargs):
        return self


def scripted(*replies: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(messages=iter(replies))


def ask(specialist: str, hypothesis: str, call_id: str) -> AIMessage:
    """A Supervisor reply that asks one Specialist to test a Hypothesis."""
    return AIMessage(content="", tool_calls=[{"name": f"ask_{specialist}", "args": {"hypothesis": hypothesis}, "id": call_id}])
