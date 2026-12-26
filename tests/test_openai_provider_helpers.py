"""Pure helpers of the OpenAI-compatible adapter: backoff, cost, format fallback, config."""

import math

import pytest

from laplace.llm.base import BudgetStop
from laplace.llm.openai_provider import (
    OpenAIProvider,
    _compute_cost,
    _format_rejected,
    _retry_delay_from,
)


def test_retry_delay_reads_server_hint_or_backs_off_bounded() -> None:
    assert _retry_delay_from(Exception("please retry in 2.5s"), 0) == 3.5
    assert _retry_delay_from(Exception("retry in 500s"), 0) == 90.0
    assert _retry_delay_from(Exception("nope"), 0) == 15.0
    assert _retry_delay_from(Exception("nope"), 9) == 90.0


def test_cost_uses_exact_decimal_pricing_and_unknown_alias_is_never_free() -> None:
    assert _compute_cost("m", 1_000_000, 2_000_000, {"m": (0.5, 1.5)}) == 3.5
    with pytest.raises(BudgetStop):
        _compute_cost("other", 1, 1, {"m": (0.5, 1.5)})


class _Err(Exception):
    def __init__(self, body):
        super().__init__("bad request")
        self.body = body


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("text", False),
        ({"error": "x"}, False),
        ({"error": {"param": "max_tokens", "message": "response_format unsupported"}}, False),
        ({"error": {"param": "response_format"}}, True),
        ({"error": {"message": 5}}, False),
        ({"error": {"message": "max_completion_tokens is invalid"}}, False),
        ({"error": {"message": "response_format is not supported"}}, True),
        ({"error": {"message": "response_format looks fine"}}, False),
        ({"message": "response_format unknown"}, True),
    ],
)
def test_format_rejection_detection(body, expected) -> None:
    assert _format_rejected(_Err(body)) is expected


def test_provider_configuration_validation() -> None:
    with pytest.raises(RuntimeError):
        OpenAIProvider("", "m", pricing={"m": (0, 0)}, pricing_version="v")
    with pytest.raises(ValueError):
        OpenAIProvider("k", "m", pricing={"m": (0, 0)}, output_cap_parameter="max_tokens",
                       pricing_version="")
    for bad in ((0,), (True, 0), (-1, 0), (math.inf, 0)):
        with pytest.raises(ValueError):
            OpenAIProvider("k", "m", pricing={"m": bad}, output_cap_parameter="max_tokens",
                           pricing_version="v")
    provider = OpenAIProvider("k", "m", name="custom", pricing={"m": (0.1, 0.2)},
                              output_cap_parameter="max_tokens", pricing_version="v")
    assert provider.model == "m" and provider.name == "custom"
