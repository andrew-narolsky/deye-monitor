"""Reads a Deye hybrid inverter over Modbus TCP (through the Solarman/Deye logger, port 502).

Returns values under the same keys as Deye Cloud (SOC, BatteryPower, TotalGridPower, ...),
so the UI does not care where the data comes from.
Register map: Deye single-phase hybrid (SUN-xK-SG0x), checked against Deye Cloud values.
"""
import socket
import struct
import threading
import time
from urllib.parse import urlparse


class ModbusError(RuntimeError):
    pass


# (start address, count) blocks, each within the 125-register Modbus limit
BLOCKS = ((59, 100), (160, 40))


class DeyeModbus:
    def __init__(self, host, port=502, unit=1, timeout=5):
        self.host, self.port, self.unit, self.timeout = host, port, unit, timeout
        self.sock = None
        self.transaction = 0
        self.lock = threading.Lock()

    # --- transport ----------------------------------------------------------

    def _recv(self, size):
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise ModbusError("Connection closed by logger")
            data += chunk
        return data

    def _read(self, address, count):
        self.transaction = (self.transaction + 1) & 0xFFFF
        self.sock.sendall(struct.pack(">HHHBBHH", self.transaction, 0, 6, self.unit, 3, address, count))
        header = self._recv(7)
        transaction, _, length, _ = struct.unpack(">HHHB", header)
        body = self._recv(length - 1)
        if transaction != self.transaction:
            raise ModbusError("Out of sync response")
        if body[0] != 3:
            raise ModbusError(f"Modbus exception {body[1] if len(body) > 1 else '?'} at register {address}")
        return struct.unpack(f">{count}H", body[2:2 + count * 2])

    def _connect(self):
        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock.settimeout(self.timeout)

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def registers(self):
        """{address: raw unsigned value} for all blocks."""
        with self.lock:
            for attempt in (1, 2):
                try:
                    if not self.sock:
                        self._connect()
                    regs = {}
                    for start, count in BLOCKS:
                        for offset, value in enumerate(self._read(start, count)):
                            regs[start + offset] = value
                    return regs
                except (OSError, ModbusError) as error:
                    self.close()
                    if attempt == 2:
                        raise ModbusError(f"Modbus {self.host}:{self.port}: {error}") from error

    # --- decoding -----------------------------------------------------------

    def inverter_data(self):
        r = self.registers()

        def signed(address):
            value = r[address]
            return value - 65536 if value >= 32768 else value

        def scaled(address, factor, is_signed=False):
            return round((signed(address) if is_signed else r[address]) * factor, 3)

        def total(address, factor=0.1):
            return round((r[address] + (r[address + 1] << 16)) * factor, 1)

        data = {
            "collectionTime": time.time(),
            "SOC": float(r[184]),
            "BatteryVoltage": scaled(183, 0.01),
            "BatteryPower": float(signed(190)),  # > 0 discharging
            "BatteryCurrent": scaled(191, 0.01, True),
            "BMSTemperature": round((r[182] - 1000) * 0.1, 1),
            "TotalGridPower": float(signed(169)),  # > 0 buying
            "GridVoltageL1L2": scaled(150, 0.1),
            "GridFrequency": scaled(79, 0.01),
            "TotalConsumptionPower": float(signed(178)),
            "InverterOutputPowerL1L2": float(signed(175)),
            "DC Temperature": round((r[90] - 1000) * 0.1, 1),
            "AC Temperature": round((r[91] - 1000) * 0.1, 1),
            "PVDailyPowerGenerationActive": scaled(108, 0.1),
            "PVCumulativePowerGenerationActive": total(96),
            "DailyConsumption": scaled(84, 0.1),
            "DailyChargingEnergy": scaled(70, 0.1),
            "DailyDischargingEnergy": scaled(71, 0.1),
            "DailyEnergyPurchased": scaled(76, 0.1),
            "DailyGridFeedIn": scaled(77, 0.1),
        }
        # PV strings: voltage (0.1 V) x current (0.1 A)
        for index, (volt, amp) in enumerate(((109, 110), (111, 112)), start=1):
            data[f"DCVoltagePV{index}"] = scaled(volt, 0.1)
            data[f"DCPowerPV{index}"] = round(r[volt] * 0.1 * r[amp] * 0.1, 1)
        data["TotalDCInputPower"] = round(data["DCPowerPV1"] + data["DCPowerPV2"], 1)
        return data


def host_from_url(url):
    return urlparse(url if "//" in url else f"//{url}").hostname


if __name__ == "__main__":
    import json
    from deye_client import load_config

    config = load_config()
    client = DeyeModbus(
        config.get("MODBUS_HOST") or host_from_url(config["APP_URL"]),
        int(config.get("MODBUS_PORT") or 502),
        int(config.get("MODBUS_UNIT") or 1),
    )
    print(json.dumps(client.inverter_data(), indent=2, ensure_ascii=False))
