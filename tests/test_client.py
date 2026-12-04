"""Simulated peripheral: error recovery, concurrency, and write validation."""

import asyncio
import hashlib
import hmac
import json
from collections import deque
from unittest.mock import AsyncMock

import pytest
from bleak.exc import BleakError

from custom_components.aosmith_ble.client import HeaterClient
from custom_components.aosmith_ble.const import MODE, WRITE_UUID
from custom_components.aosmith_ble.protocol import ProtocolError, StatusError, crc

IDENTIFIER = "HA0000000000000001"


def reply(opcode, payload=b"", status=0x80):
    body = bytes([0xDB, opcode, len(payload) + 5]) + payload + bytes([status])
    return body + bytes([crc(body)])


class FakePeripheral:
    def __init__(self):
        self.is_connected = True
        self.notify = None
        self.disconnect_callback = None
        self.writes = []
        self.registers = {(11, 0): 0x33AB, (11, 15): 4, (27, 23): 5, (2, 7): 0}
        self.expire_once = False
        self.drop_once = False
        self.apply_write = True
        self.write_then_disconnect = False
        self.delay = 0
        self.active_writes = 0
        self.max_active_writes = 0
        self.separate_duration_status = False

    async def connect(self, callback):
        self.is_connected = True
        self.disconnect_callback = callback
        return self

    async def disconnect(self):
        self.is_connected = False
        self.disconnect_callback(self)

    async def start_notify(self, _uuid, callback):
        self.notify = callback

    def send(self, packet):
        self.notify(None, packet[:4])
        self.notify(None, packet[4:])

    async def write_gatt_char(self, uuid, data, response):
        assert uuid == WRITE_UUID and response is True
        self.writes.append(data)
        self.active_writes += 1
        self.max_active_writes = max(self.max_active_writes, self.active_writes)
        try:
            await asyncio.sleep(self.delay)
            if data == b"123456":
                return
            assert crc(data[:-1]) == data[-1]
            opcode = data[1]
            if opcode == 0xF2:
                assert data == bytes.fromhex("BD F2 05 01 D8")
                self.send(reply(0x2F, status=8))
            elif opcode == 0xF0:
                assert data[3:-1] == IDENTIFIER.encode()
                self.send(reply(0x0F, b"\x01"))
            elif opcode == 0xF4:
                self.send(bytes.fromhex("DB4F079C6F80C2"))
            elif opcode == 0xF1:
                assert (
                    data[4:-1] == hmac.new(bytes.fromhex("9C6F"), IDENTIFIER.encode(), hashlib.sha1).digest()
                )
                self.send(bytes.fromhex("DB1F0580D2"))
            elif opcode == 0xA0:
                if self.drop_once:
                    self.drop_once = False
                    await self.disconnect()
                    return
                if self.expire_once:
                    self.expire_once = False
                    self.send(reply(0x02, status=0x10))
                    return
                register = tuple(data[3:5])
                if register not in self.registers:
                    self.send(reply(0x02, status=1))
                    return
                # An unrelated valid frame must not satisfy the read.
                self.send(reply(0x02, b"\x01\x01\x00\x00"))
                registers = [(register[0], register[1] + offset) for offset in range(data[5])]
                if any(reg not in self.registers for reg in registers):
                    self.send(reply(0x02, status=1))
                    return
                self.send(
                    reply(
                        0x02,
                        data[3:5] + b"".join(self.registers[reg].to_bytes(2, "big") for reg in registers),
                    )
                )
            elif opcode == 0x40:
                if self.apply_write:
                    for offset in range(0, len(data) - 6, 2):
                        self.registers[(data[3], data[4] + offset // 2)] = int.from_bytes(
                            data[5 + offset : 7 + offset], "big"
                        )
                    if self.separate_duration_status and tuple(data[3:5]) == MODE:
                        from custom_components.aosmith_ble.const import TIMED_MODE_REGISTERS

                        days, mode = data[5:7]
                        self.registers[MODE] = mode
                        if mode in TIMED_MODE_REGISTERS:
                            self.registers[TIMED_MODE_REGISTERS[mode][1]] = days
                if self.write_then_disconnect:
                    await self.disconnect()
                    raise BleakError("Write outcome unknown")
                self.send(reply(0x04))
            else:
                raise AssertionError(f"Unexpected opcode {opcode:02X}")
        finally:
            self.active_writes -= 1


@pytest.fixture
def peripheral():
    return FakePeripheral()


@pytest.fixture
def client(peripheral):
    return HeaterClient(peripheral.connect, "123456", IDENTIFIER, spacing=0, timeout=0.2)


async def test_authenticated_snapshot(client, peripheral):
    state = await client.read_state()
    assert state.target_temperature == 125
    assert (state.mode, state.availability, state.fault) == (4, 5, 0)
    assert peripheral.writes[0] == b"123456"
    assert client.authentications == 1
    assert not any(p[:2] == bytes.fromhex("BD F2") for p in peripheral.writes)
    await client.read_state()
    assert client.authentications == 1


@pytest.mark.parametrize("reject", [True, False])
async def test_first_enrollment_failure_is_shareable(client, peripheral, reject):
    client.setup_trace = deque(maxlen=100)
    original = peripheral.write_gatt_char

    async def write(uuid, data, response):
        if data[:2] != bytes.fromhex("BDF0"):
            return await original(uuid, data, response)
        if reject:
            peripheral.send(reply(0x0F, status=4))
        else:
            peripheral.notify(None, b"unrecognized")

    peripheral.write_gatt_char = write
    with pytest.raises(StatusError if reject else TimeoutError):
        await client.enroll()
    assert client.enrollment_attempted is (not reject)
    trace = client.setup_report()
    assert trace.index("subscribed") < trace.index("PIN write returned") < trace.index("write F0")
    assert "PIN write returned" in trace and "subscribed" in trace and "write F0 (22 bytes)" in trace
    assert ("reply 0F status=04" in trace) is reject
    assert "F2 check: reply status=08" in trace
    assert f"total_notifications={4 if reject else 3}" in trace
    assert IDENTIFIER not in trace and "123456" not in trace and "unrecognized" not in trace


@pytest.mark.parametrize("status", [0x80, 0x08, 0x01, None])
async def test_slot_check_is_diagnostic_only(client, peripheral, caplog, status):
    client.setup_trace = deque(maxlen=100)
    caplog.set_level("DEBUG", logger="custom_components.aosmith_ble.client")
    original = peripheral.write_gatt_char
    commands = []
    private_data = b"PRIVATE-SLOT-VALUE"

    async def write(uuid, data, response):
        commands.append(data)
        if data == bytes.fromhex("BD F2 05 01 D8"):
            assert uuid == WRITE_UUID and response is True
            if status is not None:
                peripheral.send(reply(0x2F, b"\x01" + private_data, status=status))
        else:
            await original(uuid, data, response)

    peripheral.write_gatt_char = write
    await client.enroll()
    assert commands[:2] == [b"123456", bytes.fromhex("BD F2 05 01 D8")]
    assert len(commands) == 3 and commands[2][1] == 0xF0
    assert commands[2][3:-1] == IDENTIFIER.encode()
    trace = client.setup_report()
    outcome = "no matching reply before timeout" if status is None else f"reply status={status:02X}"
    assert trace.index("subscribed") < trace.index("PIN write returned") < trace.index("write F2")
    assert trace.index(f"F2 check: {outcome}") < trace.index("write F0")
    assert f"F2 check: {outcome}" in caplog.text
    recorded = (caplog.text + trace + json.dumps(client.diagnostics())).lower()
    assert private_data.decode().lower() not in recorded and private_data.hex() not in recorded


@pytest.mark.parametrize("disconnect", [False, True])
async def test_slot_check_transport_failure_keeps_new_pairing_retryable(client, peripheral, disconnect):
    client.setup_trace = deque(maxlen=100)
    original = peripheral.write_gatt_char

    async def write(uuid, data, response):
        if data[:2] != bytes.fromhex("BD F2"):
            return await original(uuid, data, response)
        if disconnect:
            await peripheral.disconnect()
        else:
            raise TimeoutError

    peripheral.write_gatt_char = write
    with pytest.raises(BleakError if disconnect else TimeoutError):
        await client.enroll()
    assert not client.enrollment_attempted and "write F0" not in client.setup_report()
    assert "F2 check interrupted" in client.setup_report()
    peripheral.write_gatt_char = original
    await client.enroll()
    assert client.enrollment_attempted


async def test_silent_challenge_after_enrollment(client, peripheral):
    client.setup_trace = deque(maxlen=100)
    await client.enroll()
    original = peripheral.write_gatt_char

    async def write(uuid, data, response):
        if data[:2] != bytes.fromhex("BDF4"):
            await original(uuid, data, response)

    peripheral.write_gatt_char = write
    with pytest.raises(TimeoutError):
        await client.read_state()
    trace = client.setup_report()
    assert "enrollment acknowledged slot=1" in trace
    assert trace.count("write F4 returned") == 2
    assert trace.count("write F0 returned") == 1
    assert "reply 4F" not in trace
    assert IDENTIFIER not in trace and "123456" not in trace


async def test_expired_session_reauthenticates_once(client, peripheral):
    await client.read_state()
    peripheral.expire_once = True
    assert (await client.read_state()).mode == 4
    assert client.authentications == 2
    assert not any(p[1] in (0xF0, 0xF2, 0xF3) for p in peripheral.writes if p[0] == 0xBD)


@pytest.mark.parametrize("word", [0, 1, 2])
async def test_energy_preference_one_write_after_backup(client, peripheral, word):
    from custom_components.aosmith_ble.const import ENERGY_PREFERENCE

    peripheral.registers[ENERGY_PREFERENCE] = (word + 1) % 3
    before = peripheral.registers[ENERGY_PREFERENCE]

    async def save(value):
        assert value == before
        assert not any(p[:2] == b"\xbd\x40" for p in peripheral.writes)

    result = await client.test_energy_preference(word, save)
    writes = [p for p in peripheral.writes if p[:2] == b"\xbd\x40"]
    assert len(writes) == 1
    assert writes[0][3:7] == bytes([28, 75, 0, word])
    assert result["outcome"] == "readback_confirmed"
    assert result["before"] == before and result["after"] == word
    assert result["behavior_verified"] is False
    assert peripheral.registers[(11, 0)] == 0x33AB
    assert peripheral.registers[(11, 15)] == 4


async def test_energy_preference_failed_persistence_prevents_write(client, peripheral):
    peripheral.registers[(28, 75)] = 2
    save = AsyncMock(side_effect=OSError("Storage unavailable"))
    with pytest.raises(OSError):
        await client.test_energy_preference(1, save)
    assert not any(p[:2] == b"\xbd\x40" for p in peripheral.writes)
    assert client.commands[-1]["outcome"] == "not_sent"


@pytest.mark.parametrize("existing", [None, 0xFFFF, 3])
async def test_energy_preference_unreadable_or_invalid_candidate_never_falls_back(
    client, peripheral, existing
):
    if existing is not None:
        peripheral.registers[(28, 75)] = existing
    peripheral.registers[(28, 113)] = 2
    with pytest.raises(ProtocolError):
        await client.test_energy_preference(1, AsyncMock())
    assert not any(p[:2] == b"\xbd\x40" for p in peripheral.writes)
    assert not any(p[:2] == b"\xbd\xa0" and p[3:5] == bytes([28, 113]) for p in peripheral.writes)


@pytest.mark.parametrize("failure", ["disconnect", "mismatch"])
async def test_energy_preference_ambiguous_or_mismatched_write_is_not_retried(client, peripheral, failure):
    peripheral.registers[(28, 75)] = 2
    peripheral.write_then_disconnect = failure == "disconnect"
    peripheral.apply_write = failure != "mismatch"
    save = AsyncMock()
    with pytest.raises((BleakError, ProtocolError)):
        await client.test_energy_preference(1, save)
    save.assert_awaited_once_with(2)
    assert len([p for p in peripheral.writes if p[:2] == b"\xbd\x40"]) == 1
    assert client.commands[-1]["outcome"] == "unconfirmed"


async def test_energy_preference_already_matches_does_not_write(client, peripheral):
    peripheral.registers[(28, 75)] = 1
    result = await client.test_energy_preference(1, AsyncMock())
    assert result["outcome"] == "already_matches"
    assert not any(p[:2] == b"\xbd\x40" for p in peripheral.writes)


async def test_disconnect_read_retries_and_reauthenticates(client, peripheral):
    await client.read_state()
    peripheral.drop_once = True
    assert (await client.read_state()).mode == 4
    assert client.connections == 2


async def test_write_readback_and_restore(client, peripheral):
    assert (await client.set_value(MODE, 5)).mode == 5
    assert (await client.set_value(MODE, 4)).mode == 4
    assert sum(p[1] == 0x40 for p in peripheral.writes if p[0] == 0xBD) == 2


async def test_unapplied_write_is_not_reported_success_or_repeated(client, peripheral):
    peripheral.apply_write = False
    with pytest.raises(ProtocolError, match="did not confirm"):
        await client.set_value(MODE, 5)
    assert sum(p[1] == 0x40 for p in peripheral.writes if p[0] == 0xBD) == 1


async def test_uncertain_write_is_not_replayed(client, peripheral):
    peripheral.write_then_disconnect = True
    with pytest.raises(BleakError):
        await client.set_value(MODE, 5)
    assert peripheral.registers[MODE] == 5
    assert sum(p[1] == 0x40 for p in peripheral.writes if p[0] == 0xBD) == 1


async def test_parallel_calls_are_serialized(client, peripheral):
    peripheral.delay = 0.001
    await asyncio.gather(client.read_state(), client.set_value(MODE, 5), client.read_state())
    assert peripheral.max_active_writes == 1


async def test_enrollment_only_when_requested_and_diagnostics_redacted(client, peripheral):
    await client.enroll()
    await client.read_state()
    await client.disconnect()
    await client.read_state()
    assert sum(p[1] == 0xF0 for p in peripheral.writes if p[0] == 0xBD) == 1
    diag = json.dumps(client.diagnostics()).lower()
    assert IDENTIFIER.lower() not in diag
    assert IDENTIFIER.encode().hex() not in diag
    assert "123456" not in diag
    assert "9c6f" not in diag
    digest = hmac.new(bytes.fromhex("9C6F"), IDENTIFIER.encode(), hashlib.sha1).hexdigest()
    assert digest not in diag


async def test_optional_rejection_preserves_core_and_can_retry(client, peripheral):
    client.optional_registers = {"vacation_days": (11, 17), "cta_present": (27, 25)}
    peripheral.registers[(27, 25)] = 1
    state = await client.read_state()
    assert state.mode == 4
    assert state.registers == {"cta_present": 1}
    assert (11, 17) in client.unsupported_registers
    peripheral.registers[(11, 17)] = 7
    assert "vacation_days" not in (await client.read_state()).registers
    result = await client.inspect_registers(client.optional_registers)
    assert result["registers"]["vacation_days"]["raw"] == 7
    assert result["registers"]["vacation_days"]["hex"] == "0007"
    assert (await client.read_state()).registers["vacation_days"] == 7
    assert not any(p[1] == 0x40 for p in peripheral.writes if p[0] == 0xBD)


async def test_optional_timeout_keeps_core_and_stops_capture(client, peripheral):
    from unittest.mock import AsyncMock

    client.optional_registers = {"vacation_days": (11, 17), "cta_present": (27, 25)}
    original = client._read

    async def read(register):
        if register == (11, 17):
            raise TimeoutError
        return await original(register)

    client._read = AsyncMock(side_effect=read)
    state = await client.read_state()
    assert state.target_temperature == 125
    assert state.registers == {}
    assert not client.diagnostics()["connected"]
    assert client.optional_errors["vacation_days"] == "TimeoutError"
    assert (27, 25) not in [call.args[0] for call in client._read.call_args_list]
    peripheral.registers[(27, 25)] = 1
    client._read.reset_mock()
    state = await client.read_state()
    assert state.registers == {"cta_present": 1}
    assert (11, 17) not in [call.args[0] for call in client._read.call_args_list]


async def test_timed_mode_retains_duration_and_uses_single_write(client, peripheral):
    from custom_components.aosmith_ble.protocol import encode_timed_mode

    state = await client.set_value(MODE, encode_timed_mode("Vacation", 7))
    assert state.mode == 2
    assert state.mode_days == 7
    assert len([p for p in peripheral.writes if p[0] == 0xBD and p[1] == 0x40]) == 1


async def test_duration_uses_live_mode_before_mutation(client, peripheral):
    # HA saw Vacation, but someone changed the heater to Hybrid before the write.
    with pytest.raises(ProtocolError, match="Mode changed"):
        await client.set_value(MODE, 0x0702, expected_mode=2)
    assert not any(p[0] == 0xBD and p[1] == 0x40 for p in peripheral.writes)
    assert client.diagnostics()["commands"][-1]["outcome"] == "not_sent"


@pytest.mark.parametrize("mode,days", [(1, 9), (2, 7), (2, 100), (3, 7)])
async def test_timed_write_checks_separate_countdown_and_polls_without_diagnostics(
    client, peripheral, mode, days
):
    from custom_components.aosmith_ble.const import TIMED_MODE_REGISTERS

    peripheral.separate_duration_status = True
    key, register = TIMED_MODE_REGISTERS[mode]
    peripheral.registers[MODE] = mode
    peripheral.registers[register] = 0
    state = await client.set_value(MODE, (days << 8) | mode, expected_mode=mode)
    assert state.mode == mode and state.mode_days == 0
    assert state.registers[key] == days
    assert len([p for p in peripheral.writes if p[0] == 0xBD and p[1] == 0x40]) == 1
    # Countdown is independent of the originally requested duration.
    peripheral.registers[register] = 3
    assert (await client.read_state()).registers[key] == 3
    assert client.diagnostics()["commands"][-1]["outcome"] == "confirmed"


async def test_mode_alone_does_not_confirm_requested_duration(client, peripheral):
    peripheral.registers[MODE] = 2
    peripheral.registers[(11, 17)] = 100
    peripheral.apply_write = False
    with pytest.raises(ProtocolError, match="did not confirm"):
        await client.set_value(MODE, 0x0702, expected_mode=2)
    assert len([p for p in peripheral.writes if p[0] == 0xBD and p[1] == 0x40]) == 1
    assert client.diagnostics()["commands"][-1]["outcome"] == "unconfirmed"


async def test_command_results_survive_poll_traffic_without_pairing_material(client):
    await client.set_value(MODE, 5)
    for _ in range(15):
        await client.read_state()
    commands = client.diagnostics()["commands"]
    assert len(commands) == 1 and commands[0]["outcome"] == "confirmed"
    text = json.dumps(commands)
    assert IDENTIFIER not in text and "123456" not in text


async def test_failed_command_diagnostics_redact_backend_exception(client, peripheral):
    from unittest.mock import AsyncMock

    client._connector = AsyncMock(side_effect=BleakError("Device AA:BB:CC:DD:EE:FF is unavailable"))
    with pytest.raises(BleakError):
        await client.set_value(MODE, 5)
    command = client.diagnostics()["commands"][-1]
    assert command["outcome"] == "not_sent"
    assert command["error"] == "BleakError"
    assert "AA:BB:CC:DD:EE:FF" not in json.dumps(command)


async def test_hot_water_plus_checks_fresh_mode_before_write(client, peripheral):
    from custom_components.aosmith_ble.const import HOT_WATER_PLUS

    peripheral.registers[HOT_WATER_PLUS] = 0
    peripheral.registers[MODE] = 0x6402
    with pytest.raises(ProtocolError, match="requires Electric"):
        await client.set_value(HOT_WATER_PLUS, 1)
    assert not any(p[1] == 0x40 for p in peripheral.writes if p[0] == 0xBD)


async def test_energy_counter_uses_one_contiguous_read(client, peripheral):
    client.optional_registers = {"energy_wh": (27, 7)}
    peripheral.registers.update({(27, 7): 0, (27, 8): 5, (27, 9): 22852})
    assert (await client.read_state()).registers["energy_wh"] == 350532
    requests = [p for p in peripheral.writes if p[1] == 0xA0 and p[3:5] == bytes((27, 7))]
    assert len(requests) == 1 and requests[0][5] == 3
    peripheral.registers.update({(27, 8): 6, (27, 9): 0})
    assert (await client.read_state()).registers["energy_wh"] == 393216


async def test_unavailable_energy_does_not_publish_zero_or_break_controls(client, peripheral):
    client.optional_registers = {"energy_wh": (27, 7)}
    state = await client.read_state()
    assert "energy_wh" not in state.registers
    assert state.mode == 4 and state.target_temperature == 125
    peripheral.registers.update({(27, 7): 65535, (27, 8): 65535, (27, 9): 65535})
    client.unsupported_registers.clear()
    state = await client.read_state()
    assert "energy_wh" not in state.registers
    assert state.target_temperature == 125


async def test_notifications_from_closed_session_are_ignored(client, peripheral):
    await client.read_state()
    previous_callback = peripheral.notify
    await client.disconnect()
    await client.read_state()
    # Inject an old session packet that would match the next register request.
    original_write = peripheral.write_gatt_char

    async def inject_stale(uuid, data, response):
        if data[1] == 0xA0 and data[3:5] == bytes((11, 0)):
            previous_callback(None, reply(0x02, bytes.fromhex("0B00FFFF")))
        await original_write(uuid, data, response)

    peripheral.write_gatt_char = inject_stale
    assert (await client.read_state()).target_temperature == 125


async def test_temperature_write_rechecks_live_vacation_mode(client, peripheral):
    from custom_components.aosmith_ble.const import SETPOINT

    peripheral.registers[MODE] = 0x6402
    with pytest.raises(ProtocolError, match="Leave Vacation"):
        await client.set_value(SETPOINT, 0x30E4)
    assert not any(p[1] == 0x40 for p in peripheral.writes if p[0] == 0xBD)


@pytest.mark.parametrize("maximum", [None, 0, 0xFFFF, 0x33AB])
async def test_temperature_can_increase_after_lowering_without_a_moving_ceiling(client, peripheral, maximum):
    from custom_components.aosmith_ble.const import MAX_SETPOINT, SETPOINT
    from custom_components.aosmith_ble.protocol import encode_temperature

    if maximum is not None:
        peripheral.registers[MAX_SETPOINT] = maximum
    for temperature in (124, 125, 140, 150):
        state = await client.set_value(SETPOINT, encode_temperature(temperature))
        assert state.target_temperature == temperature
        assert client.commands[-1]["outcome"] == "confirmed"
    writes = sum(packet[1] == 0x40 for packet in peripheral.writes)
    for temperature in (94, 151):
        with pytest.raises(ProtocolError, match="within"):
            await client.set_value(SETPOINT, encode_temperature(temperature))
        assert client.commands[-1]["outcome"] == "not_sent"
    assert sum(packet[1] == 0x40 for packet in peripheral.writes) == writes


@pytest.mark.parametrize("word", [0x00FB, 0xFFFB])
async def test_unknown_availability_keeps_full_word_without_creating_fault(word):
    from custom_components.aosmith_ble.protocol import decode_availability

    peripheral = FakePeripheral()
    peripheral.registers[(27, 23)] = word
    client = HeaterClient(peripheral.connect, "123456", IDENTIFIER)
    state = await client.read_state()
    assert state.availability == 251
    assert state.availability_word == word
    assert state.fault == 0
    assert decode_availability(state.availability) is None
    await client.disconnect()


@pytest.mark.parametrize("raw", [0, 1, 2, 65535])
async def test_preference_inspect_preserves_candidates_without_writing(client, peripheral, raw):
    from custom_components.aosmith_ble.const import ENERGY_PREFERENCE_CANDIDATES

    # The APK's two paths disagree: preserve both raw words, never infer a setting.
    peripheral.registers[(28, 75)] = raw
    before = dict(peripheral.registers)
    result = await client.inspect_registers(ENERGY_PREFERENCE_CANDIDATES)
    contiguous = result["registers"]["energy_preference_candidate_contiguous"]
    ble = result["registers"]["energy_preference_candidate_ble"]
    assert contiguous["raw"] == raw
    assert contiguous["hex"] == f"{raw:04X}"
    assert ble["raw"] is None
    assert ble["error"] is not None
    assert peripheral.registers == before
    assert not any(p[1] == 0x40 for p in peripheral.writes)
    assert client.optional_registers == {}
    assert (await client.read_state()).mode == 4
    # A subsequent manual inspection retries a previously unsupported candidate.
    peripheral.registers[(28, 113)] = 2
    result = await client.inspect_registers(ENERGY_PREFERENCE_CANDIDATES)
    assert result["registers"]["energy_preference_candidate_ble"]["raw"] == 2
