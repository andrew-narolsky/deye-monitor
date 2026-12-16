"""macOS menu bar app that shows live data from a Deye inverter (Modbus TCP via the logger, or Deye Cloud)."""
import logging
from logging.handlers import RotatingFileHandler
import threading
import time
import subprocess
from datetime import datetime
from pathlib import Path

import rumps

import icons

from deye_client import format_power, load_config
from deye_cloud import CLOUD_KEYS, DeyeCloud
from deye_modbus import DeyeModbus, ModbusError, host_from_url

# defaults, can be overridden in .env: POLL_SECONDS, DATA_SOURCE (auto|modbus|cloud), MODBUS_HOST/PORT/UNIT
MODBUS_SECONDS = 5
CLOUD_SECONDS = 180  # inverter pushes data to the cloud every 3-5 min
RETRY_SECONDS = 10
HANG_SECONDS = 90  # a fetch running longer than this is considered stuck
RENDER_SECONDS = 30  # re-render even without new data, so stale values get hidden

LOG_FILE = Path.home() / "Library" / "Logs" / "DeyeMonitor.log"
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2)],
)
log = logging.getLogger("deye")


def is_login_error(error):
    return "Login failed" in str(error) or "Incorrect password" in str(error)


class Source:
    """Background poller: fetch() runs in a thread, result is picked up on the main thread."""

    def __init__(self, name, fetch, interval):
        self.name, self.fetch, self.interval = name, fetch, interval
        self.max_age = interval * 3 + 60  # older data is not shown
        self.next_run = 0
        self.running_since = None
        self.generation = 0
        self.pending = None
        self.result = None  # last good data
        self.error = None
        self.updated = None  # monotonic time of last good data

    def poll(self):
        now = time.monotonic()
        if self.running_since is not None:
            if now - self.running_since < HANG_SECONDS:
                return
            # a request hung despite timeouts: abandon that thread, its result will be ignored
            log.warning("%s fetch hung for %ds, starting a new one", self.name, now - self.running_since)
            self.generation += 1
            self.running_since = None
            self.next_run = 0
        if now >= self.next_run:
            self.running_since = now
            threading.Thread(target=self._run, args=(self.generation,), daemon=True).start()

    def _run(self, generation):
        try:
            result = self.fetch()
            pending, next_run = ("ok", result), time.monotonic() + self.interval
        except Exception as error:
            log.exception("%s fetch failed", self.name)
            # wrong password: stop retrying, logins get locked out after several failures
            pending = ("error", error)
            next_run = float("inf") if is_login_error(error) else time.monotonic() + RETRY_SECONDS
        if generation == self.generation:
            self.pending, self.next_run, self.running_since = pending, next_run, None

    def take(self):
        """Applies a finished fetch; returns True if something changed."""
        pending, self.pending = self.pending, None
        if pending is None:
            return False
        kind, value = pending
        if kind == "ok":
            self.result, self.error, self.updated = value, None, time.monotonic()
        else:
            self.error = value
        return True

    @property
    def age(self):
        return None if self.updated is None else time.monotonic() - self.updated

    @property
    def fresh(self):
        """Last good result, or None if it is too old to trust."""
        return self.result if self.age is not None and self.age < self.max_age else None


def kw(watts):
    return format_power(abs(watts)) if isinstance(watts, (int, float)) else "—"


def num(value, fmt="{:.1f}"):
    return fmt.format(value) if isinstance(value, (int, float)) else "—"


class DeyeApp(rumps.App):
    def __init__(self):
        super().__init__("Deye", title="☀️ …", quit_button="Вийти")
        self.config = load_config()
        source = (self.config.get("DATA_SOURCE") or "auto").lower()
        have_cloud = all(self.config.get(k) for k in CLOUD_KEYS)
        if source == "cloud" and not have_cloud:
            raise RuntimeError("DATA_SOURCE=cloud, but cloud keys are missing in .env")
        cloud = DeyeCloud(self.config).inverter_data if have_cloud else None
        modbus = DeyeModbus(
            self.config.get("MODBUS_HOST") or host_from_url(self.config["APP_URL"]),
            int(self.config.get("MODBUS_PORT") or 502),
            int(self.config.get("MODBUS_UNIT") or 1),
        ).inverter_data
        if source == "cloud":
            fetch, default_interval = cloud, CLOUD_SECONDS
        elif source == "modbus" or not cloud:
            fetch, default_interval = modbus, MODBUS_SECONDS
        else:
            fetch, default_interval = self.modbus_or_cloud(modbus, cloud), MODBUS_SECONDS
        interval = max(1, int(self.config.get("POLL_SECONDS") or default_interval))
        self.data = Source(source, fetch, interval)
        self.sources = [self.data]

        keys = ["pv", "pv_day", "house", "battery", "battery_day", "grid", "grid_day", "inverter", None,
                "status"]
        # an item without a callback is disabled and macOS draws it grey; a no-op keeps it readable
        self.items = {k: rumps.MenuItem("—", callback=lambda _: None) for k in keys if k}
        self.menu = [
            *(self.items[k] if k else None for k in keys),
            None,
            rumps.MenuItem("Оновити", callback=self.refresh_clicked, key="r"),
            rumps.MenuItem("Відкрити логер", callback=self.open_logger),
            None,
        ]
        for title, symbol in (("Оновити", "arrow.clockwise"), ("Відкрити логер", "globe")):
            self.menu[title]._menuitem.setImage_(icons.symbol(symbol))
        self.quit_button._menuitem.setImage_(icons.symbol("power"))
        # UI may only be touched from the main thread: this timer starts background fetches
        # when due and applies their results
        self.rendered_at = 0
        self.ui_timer = rumps.Timer(self.on_timer, 0.5)
        self.ui_timer.start()
        log.info("started (source: %s, every %ss)", source, interval)

    @staticmethod
    def modbus_or_cloud(modbus, cloud):
        """Modbus (fast, local); when the logger is unreachable, Deye Cloud (cached for CLOUD_SECONDS)."""
        cached = {"at": 0, "data": None}

        def fetch():
            try:
                data = modbus()
                data["source"] = "Modbus"
                return data
            except ModbusError as error:
                log.warning("modbus unavailable, using cloud: %s", error)
                if time.monotonic() - cached["at"] >= CLOUD_SECONDS or cached["data"] is None:
                    cached["data"], cached["at"] = cloud(), time.monotonic()
                    cached["data"]["source"] = "Хмара"
                return cached["data"]

        return fetch

    def on_timer(self, _):
        changed = time.monotonic() - self.rendered_at >= RENDER_SECONDS
        for source in self.sources:
            source.poll()
            changed |= source.take()
        if changed:
            self.rendered_at = time.monotonic()
            self.render()

    def refresh_clicked(self, _):
        for source in self.sources:
            source.next_run = 0

    def open_logger(self, _):
        # Safari by default (Chrome may lack the Local Network permission); BROWSER= in .env overrides it
        browser = self.config.get("BROWSER") or "Safari"
        subprocess.run(["open", "-a", browser, self.config["APP_URL"]], check=False)

    def render(self):
        cloud = self.data.fresh or {}  # keys are the same for Modbus and Deye Cloud

        pv = cloud.get("TotalDCInputPower")
        today = f"{num(cloud.get('PVDailyPowerGenerationActive'))} kWh"
        total = f"{num(cloud.get('PVCumulativePowerGenerationActive'))} kWh"
        soc = cloud.get("SOC")
        house = cloud.get("TotalConsumptionPower")

        parts = [("sym", "sun.max.fill"), ("txt", kw(pv))]
        if isinstance(soc, float):
            parts += [("sym", icons.battery_symbol(soc)), ("txt", f"{soc:.0f}%")]
        if isinstance(house, float):
            parts += [("sym", "house.fill"), ("txt", kw(house))]
        parts += [("sym", "bolt.fill"), ("txt", today)]
        if not cloud:
            parts.append(("sym", "exclamationmark.triangle.fill"))
        self.set_bar(parts)

        strings = " · ".join(
            f"PV{i} {cloud[f'DCPowerPV{i}']:.0f} W" for i in (1, 2, 3) if cloud.get(f"DCPowerPV{i}")
        )
        self.items["pv"].title = f"Сонце: {kw(pv)}" + (f"  ({strings})" if strings else "")
        self.items["pv_day"].title = f"Сьогодні {today} · всього {total}"

        self.items["house"].title = f"Будинок: {kw(house)} · сьогодні {num(cloud.get('DailyConsumption'))} kWh"

        battery = cloud.get("BatteryPower")
        if isinstance(battery, float):
            direction = "розряд" if battery > 0 else "заряд" if battery < 0 else "спокій"
            battery_text = f"{direction} {kw(battery)}"
        else:
            battery_text = "—"
        self.items["battery"].title = (
            f"Батарея: {num(soc, '{:.0f}')}% · {battery_text} · {num(cloud.get('BMSTemperature'), '{:.0f}')} °C"
        )
        self.items["battery_day"].title = (
            f"Сьогодні заряд {num(cloud.get('DailyChargingEnergy'))} · "
            f"розряд {num(cloud.get('DailyDischargingEnergy'))} kWh"
        )

        grid = cloud.get("TotalGridPower")
        if isinstance(grid, float):
            grid_text = "купуємо " + kw(grid) if grid > 0 else "віддаємо " + kw(grid) if grid < 0 else "0 W"
        else:
            grid_text = "—"
        self.items["grid"].title = f"Мережа: {grid_text} · {num(cloud.get('GridVoltageL1L2'), '{:.0f}')} V"
        self.items["grid_day"].title = (
            f"Сьогодні куплено {num(cloud.get('DailyEnergyPurchased'))} · "
            f"віддано {num(cloud.get('DailyGridFeedIn'))} kWh"
        )

        self.items["inverter"].title = (
            f"Інвертор: DC {num(cloud.get('DC Temperature'), '{:.0f}')} °C · "
            f"AC {num(cloud.get('AC Temperature'), '{:.0f}')} °C"
        )

        collected = cloud.get("collectionTime")
        origin = cloud.get("source") or ("Хмара" if self.data.name == "cloud" else "Modbus")
        when = f"дані на {datetime.fromtimestamp(collected):%H:%M}" if collected and origin == "Хмара" else ""
        self.items["status"].title = self.status_line(origin, self.data, when)

        self.set_icon("pv", "sun.max")
        self.set_icon("house", "house")
        self.set_icon("battery", icons.battery_symbol(soc))
        self.set_icon("grid", "bolt.horizontal")
        self.set_icon("inverter", "thermometer.medium")
        self.set_icon("status", "cloud" if origin == "Хмара" else "antenna.radiowaves.left.and.right")
        self.set_icon("pv_day", "calendar")
        self.set_icon("battery_day", "arrow.left.arrow.right")
        self.set_icon("grid_day", "arrow.up.arrow.down")

    def set_icon(self, key, name):
        """Symbol next to a menu item."""
        self.items[key]._menuitem.setImage_(icons.symbol(name))

    def set_bar(self, parts):
        item = getattr(self._nsapp, "nsstatusitem", None)
        if item is None:
            return
        item.setTitle_("")
        item.setImage_(icons.bar_image(parts))

    @staticmethod
    def status_line(name, source, extra=""):
        if source.error:
            if is_login_error(source.error):
                return f"{name}: неправильний логін/пароль — виправте і натисніть «Оновити»"
            return f"{name}: помилка — {source.error}"[:120]
        if source.updated:
            updated = datetime.now().timestamp() - source.age
            text = f"{name}: оновлено {datetime.fromtimestamp(updated):%H:%M:%S}"
            if source.fresh is None:
                text += " (застаріло, не показується)"
            return text + (f" · {extra}" if extra else "")
        return f"{name}: завантаження…"


if __name__ == "__main__":
    DeyeApp().run()
