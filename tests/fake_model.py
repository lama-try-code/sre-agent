from dataclasses import dataclass

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from pydantic import Field


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted AIMessages in order. LangChain's fake models raise on bind_tools, so record the
    offered tool names and ignore them."""

    offered_tools: list[str] = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.offered_tools = [t.name for t in tools]
        return self


def scripted(*replies: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(messages=iter(replies))


def done() -> AIMessage:
    """A Supervisor's readable final answer."""
    return AIMessage(content='{"hypothesis": null, "evidence_ids": [], "citation_ids": [], "rationale": "", "next_checks": []}')


def hypothesis_args(text: str) -> dict[str, str]:
    """The parts of a Hypothesis written as "<service> <state>"."""
    service, _, state = text.partition(" ")
    return {"service": service, "state_or_change": state, "signal": ""}


def ask(specialist: str, hypothesis: str, call_id: str) -> AIMessage:
    """A Supervisor reply that asks one Specialist to test a Hypothesis."""
    return AIMessage(content="", tool_calls=[{"name": f"ask_{specialist}", "args": hypothesis_args(hypothesis), "id": call_id}])


@dataclass
class FixtureAdapter:
    """Stands in for a configured data source; only its Specialist matters until real adapters land."""

    specialist: str


ALL_SPECIALISTS = {"docker": FixtureAdapter("infra"), "github": FixtureAdapter("app"), "knowledge_base": FixtureAdapter("knowledge")}
