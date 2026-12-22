"""Making a proxy forget an old key: only when the user picks it, and told as it happened."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from habluetooth import HaBluetoothConnector
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.mira_ble.config_flow import FIELD_FORGET_PROXY
from custom_components.mira_ble.const import CONF_PAIRED_SOURCE, ENCRYPTION_FAILED
from mira_ble import MiraConnectionError, PairingRequired
from mira_ble.testing import FakeValve

from .conftest import PROXY_NAME, PROXY_SOURCE, SERIAL, VALVE_ADDRESS, FakeProxyScanner
from .test_config_flow import _run_pairing, _start_bluetooth_flow

OTHER_SOURCE = "00:11:22:33:CC:03"
DEVICES = "custom_components.mira_ble.config_flow.bluetooth.async_scanner_devices_by_address"


def _refused() -> PairingRequired:
    return PairingRequired("Pairing failed due to error: 82", 82)


def _offered(result: dict[str, Any]) -> bool:
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pair_failed"
    return FIELD_FORGET_PROXY in [str(key) for key in result["data_schema"].schema]


async def _choose_to_forget(hass: HomeAssistant, result: dict[str, Any]) -> dict[str, Any]:
    """Tick the box, which only leads to the explanation."""
    assert _offered(result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {FIELD_FORGET_PROXY: True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "forget_proxy"
    assert PROXY_NAME in result["description_placeholders"]["proxy"]
    return result


async def _fail_with_an_old_key(hass: HomeAssistant, valve: FakeValve) -> dict[str, Any]:
    result = await _start_bluetooth_flow(hass)
    valve.stale_bond = True
    return await _run_pairing(hass, result["flow_id"])


# --- when it is offered -----------------------------------------------------------------------


async def test_an_old_key_is_offered_for_removal_and_pairing_then_succeeds(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _fail_with_an_old_key(hass, valve)
    assert result["errors"] == {"base": "old_key"}
    result = await _choose_to_forget(hass, result)
    assert valve.unpairs == 0  # nothing happens before the second confirmation
    result = await _run_pairing(hass, result["flow_id"])
    assert valve.unpairs == 1
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SERIAL
    assert result["data"][CONF_PAIRED_SOURCE] == PROXY_SOURCE


async def test_a_refusal_through_a_proxy_is_offered_too(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _start_bluetooth_flow(hass)
    valve.connect_error = _refused()
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "not_in_pairing_mode"}
    result = await _choose_to_forget(hass, result)
    valve.connect_error = None
    result = await _run_pairing(hass, result["flow_id"])
    assert valve.unpairs == 1
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("failure", "source"),
    [
        (_refused(), None),  # the path is not known
        (_refused(), "hci0"),  # not a proxy
        (MiraConnectionError("error 97", ENCRYPTION_FAILED), "hci0"),
        (PairingRequired("Insufficient authentication", 5, refused=False), PROXY_SOURCE),
        (MiraConnectionError("no connection slot"), PROXY_SOURCE),
        (TimeoutError(), PROXY_SOURCE),
    ],
)
async def test_other_failures_are_not_offered(
    hass: HomeAssistant,
    proxy: FakeProxyScanner,
    valve: FakeValve,
    failure: Exception,
    source: str | None,
) -> None:
    result = await _start_bluetooth_flow(hass)
    valve.connect_error, valve.source = failure, source
    result = await _run_pairing(hass, result["flow_id"])
    assert not _offered(result)


@pytest.mark.parametrize("answer", [{}, {FIELD_FORGET_PROXY: False}])
async def test_declining_only_tries_pairing_again(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve, answer: dict[str, bool]
) -> None:
    result = await _fail_with_an_old_key(hass, valve)
    assert _offered(result)
    connects = valve.connects
    result = await hass.config_entries.flow.async_configure(result["flow_id"], answer)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert valve.connects == connects + 1
    assert valve.unpairs == 0
    assert _offered(result)  # still there if they change their mind


@pytest.mark.parametrize("start", ["start_reauth_flow", "start_reconfigure_flow"])
async def test_re_pairing_forgets_nothing_until_the_user_picks_it(
    hass: HomeAssistant, setup_entry: MockConfigEntry, valve: FakeValve, start: str
) -> None:
    valve.stale_bond = True
    result = await getattr(setup_entry, start)(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert valve.unpairs == 0
    result = await _choose_to_forget(hass, result)
    assert valve.unpairs == 0
    result = await _run_pairing(hass, result["flow_id"])
    assert valve.unpairs == 1
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] in ("reauth_successful", "reconfigure_successful")
    await hass.async_block_till_done()


async def test_polling_never_forgets(
    hass: HomeAssistant, setup_entry: MockConfigEntry, valve: FakeValve
) -> None:
    for valve.stale_bond, valve.connect_error in ((True, None), (False, _refused())):
        for _ in range(4):
            await setup_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert valve.unpairs == 0


# --- when it does not go to plan --------------------------------------------------------------


async def test_a_proxy_that_cannot_forget_says_so_and_is_not_offered_again(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.can_unpair = False
    connects = valve.connects
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "forget_unsupported"}
    assert PROXY_NAME in result["description_placeholders"]["source"]
    assert not _offered(result)
    assert valve.connects == connects  # the existing pairing was left alone, not retried


async def test_a_failed_removal_is_not_called_a_success(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.unpair_error = MiraConnectionError("timed out unpairing")
    connects = valve.connects
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "forget_failed"}
    assert "timed out unpairing" in result["description_placeholders"]["reason"]
    assert valve.connects == connects
    # It can be tried again.
    valve.unpair_error = None
    result = await _choose_to_forget(hass, result)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_another_proxy_answering_is_told_plainly_and_the_first_stays_on_offer(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.unpair_source = OTHER_SOURCE
    connects = valve.connects
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "other_proxy_forgot"}
    placeholders = result["description_placeholders"]
    assert PROXY_NAME in placeholders["source"]
    assert placeholders["other"] == OTHER_SOURCE
    assert placeholders["forgotten"] == ""  # no claim that the old key is gone
    assert valve.connects == connects
    valve.unpair_source, valve.source = None, PROXY_SOURCE
    result = await _choose_to_forget(hass, result)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_an_unknown_path_is_not_taken_for_the_right_proxy(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.source = None
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "other_proxy_forgot"}
    assert result["description_placeholders"]["other"] == "an unknown adapter"


async def test_a_proxy_that_no_longer_hears_the_valve_is_not_replaced_by_another(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    with patch(DEVICES, return_value=[]):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "forget_proxy"
    assert result["errors"] == {"base": "proxy_out_of_range"}
    # It can also go quiet between Submit and the task.
    found = bluetooth.async_scanner_devices_by_address(hass, VALVE_ADDRESS, connectable=True)
    with patch(DEVICES, side_effect=[found, []]):
        result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "proxy_out_of_range"}
    assert valve.unpairs == 0
    assert _offered(result)


async def test_nothing_is_forgotten_while_another_adapter_could_answer(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    """Home Assistant marks down the path that just failed, so the other one would be picked."""
    result = await _fail_with_an_old_key(hass, valve)
    connector = HaBluetoothConnector(
        client=MagicMock(), source=OTHER_SOURCE, can_connect=lambda: True
    )
    other = FakeProxyScanner(OTHER_SOURCE, "other-proxy", connector, True)
    unregister = bluetooth.async_register_scanner(hass, other, connection_slots=3)
    other.inject(rssi=-90)
    result = await _choose_to_forget(hass, result)
    assert result["errors"] == {"base": "other_adapters_in_range"}  # said before pairing mode
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "other_adapters_in_range"}
    assert valve.unpairs == 0
    unregister()
    result = await _run_pairing(hass, result["flow_id"])
    assert valve.unpairs == 1
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_unticking_the_box_goes_back_to_plain_pairing(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.stale_bond = False  # the first failure was only a dropped link
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {FIELD_FORGET_PROXY: False}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert valve.unpairs == 0


async def test_a_failed_removal_through_another_proxy_names_that_one(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.unpair_error, valve.source = MiraConnectionError("timed out"), OTHER_SOURCE
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "forget_failed_elsewhere"}
    assert result["description_placeholders"]["other"] == OTHER_SOURCE
    assert PROXY_NAME in result["description_placeholders"]["proxy"]  # still the one on offer


@pytest.mark.parametrize("failure", [_refused(), MiraConnectionError("no connection slot")])
async def test_a_retry_through_another_proxy_keeps_the_one_with_the_old_key_on_offer(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve, failure: Exception
) -> None:
    result = await _fail_with_an_old_key(hass, valve)
    valve.connect_error, valve.source = failure, OTHER_SOURCE
    result = await _run_pairing(hass, result["flow_id"])
    assert _offered(result)
    assert PROXY_NAME in result["description_placeholders"]["proxy"]


async def test_an_unexpected_error_after_the_removal_still_says_the_key_is_gone(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.connect_error = RuntimeError("boom")
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "unknown"}
    assert "has forgotten its old pairing" in result["description_placeholders"]["forgotten"]
    assert not _offered(result)


async def test_the_window_closing_after_the_removal_says_the_old_key_is_gone(
    hass: HomeAssistant, proxy: FakeProxyScanner, valve: FakeValve
) -> None:
    result = await _choose_to_forget(hass, await _fail_with_an_old_key(hass, valve))
    valve.connect_error = _refused()
    with patch(
        "custom_components.mira_ble.config_flow.remove_bluez_bond", AsyncMock(return_value=True)
    ) as remove:
        result = await _run_pairing(hass, result["flow_id"])
    remove.assert_not_awaited()  # a local adapter's own pairing is not part of this
    assert valve.unpairs == 1
    assert result["errors"] == {"base": "not_in_pairing_mode"}
    assert "has forgotten its old pairing" in result["description_placeholders"]["forgotten"]
    assert not _offered(result)
    # Pairing mode again is all it takes, and the removal is not repeated.
    valve.connect_error = None
    result = await _run_pairing(hass, result["flow_id"])
    assert valve.unpairs == 1
    assert result["type"] is FlowResultType.CREATE_ENTRY
