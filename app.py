"""macOS menu bar app that shows live data from a Deye inverter (local logger + Deye Cloud)."""
import logging
from logging.handlers import RotatingFileHandler
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

import rumps

from deye_client import DeyeLogger, format_power, load_config
from deye_cloud import CLOUD_KEYS, DeyeCloud

LOCAL_SECONDS = 60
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
            if self.name == "local":
                log.info("local: %s", result.info)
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
        logger = DeyeLogger(self.config)
        self.local = Source("local", logger.status, LOCAL_SECONDS)
        self.sources = [self.local]
        self.cloud = None
        if all(self.config.get(k) for k in CLOUD_KEYS):
            self.cloud = Source("cloud", DeyeCloud(self.config).inverter_data, CLOUD_SECONDS)
            self.sources.append(self.cloud)

        keys = ["pv", "pv_day", "house", "battery", "battery_day", "grid", "grid_day", "inverter", None,
                "local_status", "cloud_status"]
        self.items = {k: rumps.MenuItem("—") for k in keys if k}
        self.menu = [
            *(self.items[k] if k else None for k in keys),
            None,
            rumps.MenuItem("Оновити", callback=self.refresh_clicked, key="r"),
            rumps.MenuItem("Відкрити логер", callback=self.open_logger),
            None,
        ]
        # UI may only be touched from the main thread: this timer starts background fetches
        # when due and applies their results
        self.rendered_at = 0
        self.ui_timer = rumps.Timer(self.on_timer, 0.5)
        self.ui_timer.start()
        log.info("started (cloud: %s)", bool(self.cloud))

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
        webbrowser.open(self.config["APP_URL"])

    def render(self):
        local = self.local.fresh
        cloud = (self.cloud.fresh if self.cloud else None) or {}

        # cloud first: the logger's web page lags (daily counter stuck at 0.0, power 10x off)
        if cloud:
            pv = cloud.get("TotalDCInputPower")
            today = f"{num(cloud.get('PVDailyPowerGenerationActive'))} kWh"
            total = f"{num(cloud.get('PVCumulativePowerGenerationActive'))} kWh"
        elif local:
            pv, today, total = local.power_w, local.get("yieldToday"), local.get("totalYield")
        else:
            pv, today, total = None, "—", "—"
        soc = cloud.get("SOC")
        house = cloud.get("TotalConsumptionPower")

        title = [f"☀️ {kw(pv)}"]
        if isinstance(soc, float):
            title.append(f"🔋{soc:.0f}%")
        if isinstance(house, float):
            title.append(f"🏠{kw(house)}")
        title.append(f"⚡{today}")
        if not local and not cloud:
            title.append("⚠")
        self.title = " · ".join(title)

        strings = " · ".join(
            f"PV{i} {cloud[f'DCPowerPV{i}']:.0f} W" for i in (1, 2, 3) if cloud.get(f"DCPowerPV{i}")
        )
        self.items["pv"].title = f"☀️ Сонце: {kw(pv)}" + (f"  ({strings})" if strings else "")
        self.items["pv_day"].title = f"      сьогодні {today} · всього {total}"

        self.items["house"].title = f"🏠 Будинок: {kw(house)} · сьогодні {num(cloud.get('DailyConsumption'))} kWh"

        battery = cloud.get("BatteryPower")
        if isinstance(battery, float):
            direction = "розряд" if battery > 0 else "заряд" if battery < 0 else "спокій"
            battery_text = f"{direction} {kw(battery)}"
        else:
            battery_text = "—"
        self.items["battery"].title = (
            f"🔋 Батарея: {num(soc, '{:.0f}')}% · {battery_text} · {num(cloud.get('BMSTemperature'), '{:.0f}')} °C"
        )
        self.items["battery_day"].title = (
            f"      сьогодні заряд {num(cloud.get('DailyChargingEnergy'))} · "
            f"розряд {num(cloud.get('DailyDischargingEnergy'))} kWh"
        )

        grid = cloud.get("TotalGridPower")
        if isinstance(grid, float):
            grid_text = "купуємо " + kw(grid) if grid > 0 else "віддаємо " + kw(grid) if grid < 0 else "0 W"
        else:
            grid_text = "—"
        self.items["grid"].title = f"⚡ Мережа: {grid_text} · {num(cloud.get('GridVoltageL1L2'), '{:.0f}')} V"
        self.items["grid_day"].title = (
            f"      сьогодні куплено {num(cloud.get('DailyEnergyPurchased'))} · "
            f"віддано {num(cloud.get('DailyGridFeedIn'))} kWh"
        )

        alerts = local.get("alerts", "0") if local else "—"
        self.items["inverter"].title = (
            f"🌡 Інвертор: DC {num(cloud.get('DC Temperature'), '{:.0f}')} °C · "
            f"AC {num(cloud.get('AC Temperature'), '{:.0f}')} °C · аварії: {'немає' if alerts == '0' else alerts}"
        )

        self.items["local_status"].title = self.status_line("Логер", self.local)
        if self.cloud:
            collected = cloud.get("collectionTime")
            when = f"дані на {datetime.fromtimestamp(collected):%H:%M}" if collected else ""
            self.items["cloud_status"].title = self.status_line("Хмара", self.cloud, when)
        else:
            self.items["cloud_status"].title = "Хмара: не налаштована (.env)"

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
