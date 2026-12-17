from langchain_core.messages import AIMessage

from sre_agent.benchmark import Case, score_case

CASE = Case(
    prompt="Is the api service up?",
    tool="service_status",
    args={"service": "api"},
)


def reply_calling(name, args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "1"}])


def test_right_tool_and_args_scores_both():
    result = score_case(CASE, reply_calling("service_status", {"service": "api"}))
    assert (result.tool_correct, result.args_valid, result.malformed) == (True, True, False)


def test_wrong_tool_scores_nothing():
    result = score_case(CASE, reply_calling("error_rate", {"service": "api", "window_minutes": 15}))
    assert (result.tool_correct, result.args_valid, result.malformed) == (False, False, False)


def test_right_tool_wrong_value_is_not_args_valid():
    result = score_case(CASE, reply_calling("service_status", {"service": "worker"}))
    assert (result.tool_correct, result.args_valid) == (True, False)


def test_service_outside_enum_is_not_args_valid():
    result = score_case(CASE, reply_calling("service_status", {"service": "payments"}))
    assert result.args_valid is False


def test_text_answer_without_tool_call_is_malformed():
    result = score_case(CASE, AIMessage(content="The api looks fine."))
    assert (result.tool_correct, result.malformed) == (False, True)


def test_unparseable_tool_call_is_malformed():
    reply = AIMessage(
        content="",
        invalid_tool_calls=[{"name": "service_status", "args": "{service: api", "id": "1", "error": "bad json"}],
    )
    assert score_case(CASE, reply).malformed is True


def test_expected_args_only_need_to_match_given_keys():
    case = Case(prompt="Errors on api?", tool="error_rate", args={"service": "api"})
    result = score_case(case, reply_calling("error_rate", {"service": "api", "window_minutes": 30}))
    assert result.args_valid is True


def test_args_are_compared_after_schema_coercion():
    case = Case(prompt="Restarts of worker in 60 min?", tool="restart_count", args={"service": "worker", "window_minutes": 60})
    result = score_case(case, reply_calling("restart_count", {"service": "worker", "window_minutes": "60"}))
    assert result.args_valid is True


def test_omitted_arg_equal_to_default_counts_as_given():
    case = Case(prompt="Error logs on api?", tool="search_logs", args={"service": "api", "level": "error"})
    assert score_case(case, reply_calling("search_logs", {"service": "api"})).args_valid is True


def test_more_than_one_tool_call_is_not_correct():
    reply = AIMessage(content="", tool_calls=[
        {"name": "service_status", "args": {"service": "api"}, "id": "1"},
        {"name": "error_rate", "args": {"service": "api"}, "id": "2"},
    ])
    result = score_case(CASE, reply)
    assert (result.tool_correct, result.args_valid, result.malformed) == (False, False, False)
