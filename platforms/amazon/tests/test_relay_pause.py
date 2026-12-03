"""Tests for the pure parts of scripts/relay_pause.py."""

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "relay_pause.py"
_spec = importlib.util.spec_from_file_location("relay_pause", _PATH)
relay_pause = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay_pause)

STACK_PARAMS = ["Environment", "ReportRelayEnabled", "OrderRelayEnabled", "AlertEmail"]


def _change(logical_id, action="Modify", replacement="False"):
    return {
        "ResourceChange": {
            "Action": action,
            "LogicalResourceId": logical_id,
            "ResourceType": "AWS::Lambda::EventSourceMapping",
            "Replacement": replacement,
        }
    }


def test_build_parameters_keeps_every_other_value():
    params = relay_pause.build_parameters(STACK_PARAMS, {"OrderRelayEnabled": "false"})
    assert params == [
        {"ParameterKey": "Environment", "UsePreviousValue": True},
        {"ParameterKey": "ReportRelayEnabled", "UsePreviousValue": True},
        {"ParameterKey": "OrderRelayEnabled", "ParameterValue": "false"},
        {"ParameterKey": "AlertEmail", "UsePreviousValue": True},
    ]


def test_build_parameters_refuses_before_the_setting_is_deployed():
    with pytest.raises(SystemExit, match="Deploy the pause setting first"):
        relay_pause.build_parameters(["Environment"], {"OrderRelayEnabled": "false"})


def test_selected_relays():
    assert relay_pause.selected("both") == ["report", "order"]
    assert relay_pause.selected("order") == ["order"]


def test_allowed_trigger_change_passes():
    allowed = {"OrderRelayFunctionOrderChange"}
    assert (
        relay_pause.unexpected_changes(
            [_change("OrderRelayFunctionOrderChange")], allowed
        )
        == []
    )


@pytest.mark.parametrize(
    "change",
    [
        _change("ReportRelayFunctionReportReady"),  # a relay that wasn't selected
        _change("FeedRelayFunctionFeedReady"),
        _change("OrderRelayFunctionOrderChange", replacement="True"),
        _change("OrderRelayFunctionOrderChange", replacement="Conditional"),
        _change("OrderRelayFunctionOrderChange", action="Remove"),
        _change("OrderChangeQueue"),
    ],
)
def test_anything_else_is_refused(change):
    allowed = {"OrderRelayFunctionOrderChange"}
    assert relay_pause.unexpected_changes([change], allowed)


def test_wanted_values_match_the_trigger_states():
    for value in relay_pause.WANTED.values():
        assert value in relay_pause.MAPPING_STATE
