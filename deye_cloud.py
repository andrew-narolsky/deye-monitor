"""Read-only client for Deye Cloud OpenAPI (developer.deyecloud.com).

Only data endpoints are used; control endpoints (/order/...) are deliberately not implemented.
"""
import hashlib
import json
import time

import requests

from deye_client import load_config

BASE_URL = "https://eu1-developer.deyecloud.com/v1.0"
CLOUD_KEYS = ("DEYE_APP_ID", "DEYE_APP_SECRET", "DEYE_EMAIL", "DEYE_PASSWORD")


class CloudError(RuntimeError):
    pass


class DeyeCloud:
    def __init__(self, config, base_url=BASE_URL, timeout=15):
        missing = [k for k in CLOUD_KEYS if not config.get(k)]
        if missing:
            raise CloudError(f"Missing config: {', '.join(missing)}")
        self.config = config
        self.base_url = config.get("DEYE_BASE_URL") or base_url
        self.timeout = timeout
        self.http = requests.Session()
        self.token = None
        self.token_expires = 0

    def _post(self, path, body, params=None, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"bearer {self._token()}"
        response = self.http.post(f"{self.base_url}{path}", params=params, json=body, headers=headers, timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        if not data.get("success", True) or str(data.get("code", "1000000")) not in ("1000000", "0"):
            raise CloudError(f"{path}: {data.get('msg') or data}")
        return data

    def _token(self):
        if self.token and time.time() < self.token_expires:
            return self.token
        data = self._post(
            "/account/token",
            {
                "appSecret": self.config["DEYE_APP_SECRET"],
                "email": self.config["DEYE_EMAIL"],
                "password": hashlib.sha256(self.config["DEYE_PASSWORD"].encode()).hexdigest(),
            },
            params={"appId": self.config["DEYE_APP_ID"]},
            auth=False,
        )
        self.token = data["accessToken"]
        # expiresIn is in seconds; refresh a bit earlier
        self.token_expires = time.time() + int(data.get("expiresIn", 3600)) - 300
        return self.token

    def stations(self):
        return self._post("/station/listWithDevice", {"page": 1, "size": 20}).get("stationList", [])

    def station_latest(self, station_id):
        return self._post("/station/latest", {"stationId": station_id})

    def device_latest(self, serials):
        return self._post("/device/latest", {"deviceList": list(serials)}).get("deviceDataList", [])

    def inverter_data(self):
        """Latest inverter values of DEYE_STATION_ID as {key: float or str}, plus collection time."""
        if not getattr(self, "inverter_sn", None):
            station_id = int(self.config.get("DEYE_STATION_ID") or 0)
            stations = self.stations()
            station = next((s for s in stations if s["id"] == station_id), None) if station_id else stations[0]
            if not station:
                raise CloudError(f"Station {station_id} not found")
            inverters = [d["deviceSn"] for d in station.get("deviceListItems", []) if d.get("deviceType") == "INVERTER"]
            if not inverters:
                raise CloudError(f"No inverter in station {station['name']}")
            self.inverter_sn = inverters[0]
        devices = self.device_latest([self.inverter_sn])
        if not devices:
            raise CloudError("No data for inverter")
        data = {"collectionTime": devices[0].get("collectionTime")}
        for item in devices[0].get("dataList", []):
            try:
                data[item["key"]] = float(item["value"])
            except (TypeError, ValueError):
                data[item["key"]] = item["value"]
        return data


if __name__ == "__main__":
    cloud = DeyeCloud(load_config())
    stations = cloud.stations()
    print("== stations ==")
    print(json.dumps(stations, indent=2, ensure_ascii=False))
    for station in stations:
        print(f"== station/latest {station.get('id')} ==")
        print(json.dumps(cloud.station_latest(station["id"]), indent=2, ensure_ascii=False))
        serials = [d["deviceSn"] for d in station.get("deviceListItems", []) if d.get("deviceType") == "INVERTER"]
        if serials:
            print(f"== device/latest {serials} ==")
            print(json.dumps(cloud.device_latest(serials), indent=2, ensure_ascii=False))
