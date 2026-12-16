"""Client for the local web UI of a Deye / Solarman logger (encrypted CGI protocol).

Protocol (from the logger's js/utils.js):
  * every request path is a CGI url, sent as /<base64(url)> (key exchange) or
    /<base64(AES(url))> (everything else);
  * AES-128-CBC, key = iv = 16-digit random number, zero padding;
  * the AES key is handed to the logger via require.cgi (RSA public key) + send.cgi;
  * responses are base64(AES(text)) + "result_end", text wraps JSON in json_start ... json_end.
"""
import base64
import json
import os
import random
import re
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import requests
from Crypto.Cipher import AES, PKCS1_v1_5
from Crypto.PublicKey import RSA

UNENCRYPTED = ("require", "send")
# logger reports currentPower 10x too high (checked against the inverter display)
CURRENT_POWER_DIVIDER = 10


class LoggerError(RuntimeError):
    pass


@dataclass
class DeyeStatus:
    raw: dict

    @property
    def info(self):
        """inverter.info as {key: value}, e.g. currentPower, yieldToday, totalYield."""
        return {i.get("key"): i.get("value") for i in self.raw.get("inverter", {}).get("info") or []}

    def get(self, key, default="—"):
        value = self.info.get(key)
        return default if value in (None, "") else value

    def number(self, key):
        value = str(self.info.get(key, "")).split()
        try:
            return float(value[0]) if value else None
        except ValueError:
            return None

    @property
    def power_w(self):
        """Current power in W. Firmware DYDA_WiBLE_1.7.2 reports it in 0.1 W while labelling it "W"."""
        value = self.number("currentPower")
        return None if value is None else value / CURRENT_POWER_DIVIDER


def format_power(watts):
    if watts is None:
        return "—"
    return f"{watts / 1000:.2f} kW" if watts >= 1000 else f"{watts:.0f} W"


def env_candidates():
    """Places where .env is looked up, most specific first."""
    paths = [Path.home() / ".deye.env"]
    if getattr(sys, "frozen", False):
        paths.append(Path(getattr(sys, "_MEIPASS", "")) / ".env")
    paths.append(Path(__file__).resolve().parent / ".env")
    return paths


def load_config():
    config = {}
    for path in env_candidates():
        if path.is_file():
            for line in path.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    config[key.strip()] = value.strip().strip('"').strip("'")
            break
    for key in ("APP_URL", "APP_LOGIN", "APP_PASS"):
        if os.environ.get(key):
            config[key] = os.environ[key]
    # Modbus needs only the logger address; login/password are for the web CGI, the cloud keys for Deye Cloud
    if not config.get("APP_URL") and not config.get("MODBUS_HOST"):
        raise LoggerError("Missing config: APP_URL (or MODBUS_HOST)")
    if not config.get("APP_URL"):
        config["APP_URL"] = f"http://{config['MODBUS_HOST']}/"
    return config


def parse_json_block(text):
    start, end = text.find("json_start"), text.find("json_end")
    if start == -1 or end == -1:
        return text
    content = text[start + len("json_start"):end]
    try:
        return json.loads(content)
    except ValueError:
        return content


def parse_public_key(text):
    """Rebuilds a clean PEM from the logger's key (it may have escaped newlines or trailing junk)."""
    text = text.replace("\\n", "\n").replace("\\r", "")
    match = re.search(r"-----BEGIN ([A-Z ]*)PUBLIC KEY-----(.*?)(?:-----END|$)", text, re.S)
    if not match:
        raise LoggerError(f"Unexpected public key response: {text[:80]!r}")
    body = re.sub(r"[^A-Za-z0-9+/=]", "", match.group(2))
    try:
        return RSA.import_key(base64.b64decode(body))
    except ValueError as error:
        raise LoggerError(f"Cannot read public key ({error}): {text!r}") from error


class DeyeLogger:
    def __init__(self, config, timeout=10):
        self.base = config["APP_URL"].rstrip("/")
        if not config.get("APP_LOGIN") or not config.get("APP_PASS"):
            raise LoggerError("Missing config: APP_LOGIN, APP_PASS")
        self.user = config["APP_LOGIN"]
        self.password = config["APP_PASS"]
        self.timeout = timeout
        self.http = requests.Session()
        self.key = None
        self.logged_in = False

    # --- crypto -------------------------------------------------------------

    def _aes(self):
        key = self.key.encode()
        return AES.new(key, AES.MODE_CBC, iv=key)

    def _encrypt_url(self, url):
        if url.split(".")[0] in UNENCRYPTED or not self.key:
            return base64.b64encode(url.encode()).decode()
        data = url.encode()
        data += b"\0" * (16 - len(data) % 16)
        return base64.b64encode(self._aes().encrypt(data)).decode()

    def _decrypt(self, text, url):
        if url.split(".")[0] in UNENCRYPTED or not self.key:
            return text
        if "result_end" not in text:
            return text
        payload = text[:text.rfind("result_end")]
        try:
            plain = self._aes().decrypt(base64.b64decode(payload))
        except ValueError:
            return None
        return plain.rstrip(b"\0").decode("utf-8", "replace") or None

    # --- transport ----------------------------------------------------------

    def _get(self, cgi, query=""):
        while True:
            url = f"{cgi}?{query + '&' if query else ''}t={random.random()}"
            path = self._encrypt_url(url)
            # browser resolves "/..." as root-relative and "//..." as another host — avoid both
            if not path.startswith("/"):
                break
        response = self.http.get(f"{self.base}/{path}", timeout=self.timeout)
        response.raise_for_status()
        text = self._decrypt(response.text, url)
        if text is None:
            raise LoggerError("Cannot decrypt response (key out of sync)")
        return parse_json_block(text)

    def _exchange_key(self):
        self.key = None
        public_key = self._get("require.cgi")
        if not isinstance(public_key, str) or "BEGIN PUBLIC KEY" not in public_key:
            raise LoggerError(f"Unexpected public key response: {str(public_key)[:80]}")
        key = str(secrets.randbelow(9 * 10**15) + 10**15)
        cipher = PKCS1_v1_5.new(parse_public_key(public_key))
        encrypted = base64.b64encode(cipher.encrypt(key.encode())).decode()
        result = self._get("send.cgi", f"key={encrypted}")
        if "success" not in str(result):
            raise LoggerError(f"Key exchange failed: {str(result)[:80]}")
        self.key = key

    def _login(self):
        result = self._get("login.cgi", f"user={quote(self.user)}&password={quote(self.password)}")
        if not isinstance(result, dict) or result.get("status") != "success":
            # do not retry: the logger locks out after several wrong passwords
            raise LoggerError(f"Login failed: {result}")
        self.logged_in = True

    def connect(self):
        self.logged_in = False
        self._exchange_key()
        self._login()

    def call(self, cgi, query=""):
        """Encrypted CGI call; reconnects once if the session/key was lost."""
        for attempt in (1, 2):
            try:
                if not (self.key and self.logged_in):
                    self.connect()
                result = self._get(cgi, query)
                if isinstance(result, dict) and result.get("token_timeout"):
                    raise LoggerError("Session expired")
                return result
            except (LoggerError, requests.ConnectionError) as error:
                if isinstance(error, LoggerError) and str(error).startswith("Login failed"):
                    raise
                self.key, self.logged_in = None, False
                if attempt == 2:
                    raise

    def status(self):
        result = self.call("status.cgi")
        if not isinstance(result, dict):
            raise LoggerError(f"Unexpected status response: {str(result)[:80]}")
        return DeyeStatus(result)


if __name__ == "__main__":
    status = DeyeLogger(load_config()).status()
    print(json.dumps(status.raw, indent=2, ensure_ascii=False))
    print("power (corrected):", format_power(status.power_w))
