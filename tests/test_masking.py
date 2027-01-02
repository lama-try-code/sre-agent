"""No secret in a log line leaves an adapter (issue #32)."""

import time

import pytest

from sre_agent.masking import EXCERPT_CHARS, excerpt, mask


@pytest.mark.parametrize("line", [
    "connecting to postgres://app:hunter2@db:5432/orders",
    "connecting to redis://:hunter2@redis:6379",
    "connecting to amqp://app:p@hunter2@mq/",
    "password=hunter2",
    "DB_PASSWORD: hunter2, retrying",
    '{"db_password": "hunter2 with spaces", "ok": true}',
    '{"password": "a\\"hunter2"}',
    'msg="login failed password=\\"hunter2 x\\" user=app"',
    '{"exc": "config {\\"client_secret\\": \\"hunter2\\"}"}',
    "GET /login?user=a&token=hunter2&page=1",
    "X-Api-Key: hunter2",
    "aws_secret_access_key = hunter2",
    "worker --db-password hunter2 --verbose",
    "Authorization: Basic hunter2",
    '{"Authorization": "Bearer hunter2"}',
    "sent bearer hunter2",
    'password="hunter2 cut off',
    "DB_PASS=hunter2 worker starting",
    '{"msg": "x", "pass": "hunter2"}',
    "connecting to postgres://app:hun/hunter2@db:5432/orders",
    "Cookie: session=hunter2; theme=dark",
])
def test_a_secret_is_hidden(line):
    assert "hunter2" not in mask(line)
    assert "***" in mask(line)


def test_keys_known_by_their_shape_are_hidden():
    # built here, so that no scanner takes this file for a leak
    for key in ("AKIA" + "A1" * 8, "ghp_" + "a1" * 18, "eyJ" + "hbGci" + ".eyJzdWIi" + ".c2ln", "sk_live_" + "a1" * 12, "xoxb-" + "a1" * 12, "glpat-" + "a1" * 10):
        assert mask(f"used {key} here") == "used *** here"


def test_the_rest_of_the_line_stays():
    assert mask('{"password": "x", "level": "error"}') == '{"password": ***, "level": "error"}'
    assert mask("bypass=1 compass: north") == "bypass=1 compass: north"
    assert mask("GET http://api:8000/orders?page=2 failed") == "GET http://api:8000/orders?page=2 failed"


def test_an_excerpt_is_one_short_line_and_masked_before_it_is_cut():
    text = "x" * (EXCERPT_CHARS - 12) + "\npassword=hunter2" + " y" * 200

    assert len(excerpt(text)) == EXCERPT_CHARS
    assert "\n" not in excerpt(text)
    assert "hun" not in excerpt(text)


@pytest.mark.parametrize("part", ["a", "://", "password", 'password=\\"', "eyJ", "eyJ-", "eyJ.", "-", "\\", "token ", "authorization="])
def test_a_long_line_takes_no_long_time(part):
    began = time.perf_counter()
    mask(part * (200_000 // len(part)))
    assert time.perf_counter() - began < 2


def test_a_quoted_value_of_backslashes_takes_no_long_time():
    began = time.perf_counter()
    mask('password=\\"' + "\\" * 16_000 + "x")
    assert time.perf_counter() - began < 0.5
