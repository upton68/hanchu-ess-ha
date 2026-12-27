"""Mocked unit tests for HanchuessApiClient.

These run fully offline — no live credentials, no Home Assistant — by mocking the
aiohttp layer with aioresponses. They pin the API client's behaviour and error
contract.
"""
import asyncio
import json
import logging
from pathlib import Path

import aiohttp
import pytest
from aioresponses import aioresponses

from custom_components.hanchuess.api import HanchuessApiClient, ReauthRequired
from custom_components.hanchuess.const import BASE_URL
from custom_components.hanchuess.crypto import _decrypt_payload

LOGIN = f"{BASE_URL}/gateway/identify/auth/token"
REFRESH = f"{BASE_URL}/gateway/identify/auth/token/refresh"
DEVICE_LIST = f"{BASE_URL}/gateway/app/ha/getDeviceList"
STATION_DETAIL = f"{BASE_URL}/gateway/platform/station/detail"
STATION_INFO = f"{BASE_URL}/gateway/platform/homePage/stationInfo"
STATUS = f"{BASE_URL}/gateway/app/ha/getDeviceStatus"
STATISTICS = f"{BASE_URL}/gateway/app/ha/getDeviceStatistics"
MENU = f"{BASE_URL}/gateway/app/ha/menu"
IOT_GET = f"{BASE_URL}/gateway/app/ha/iotGet"
PLATFORM_IOT_GET = f"{BASE_URL}/gateway/platform/deviceNew/iotGet"
IOT_SET = f"{BASE_URL}/gateway/app/ha/iotSet"
FAST = f"{BASE_URL}/gateway/app/ha/fastChargeDischarge"
BMS = f"{BASE_URL}/gateway/platform/bmsInfo/queryBatteryDataDivisions"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def hass():
    """Stand-in for Home Assistant's hass object.

    The client only uses it to obtain a shared aiohttp session via
    async_get_clientsession(hass) — the autouse fixture below mocks that
    call, so this placeholder is never actually touched.
    """
    return object()


@pytest.fixture(autouse=True)
def _mock_ha_session(monkeypatch):
    """Make async_get_clientsession(hass) return a real aiohttp.ClientSession.

    aioresponses patches at the aiohttp.ClientSession level, so as long as
    the client obtains a real ClientSession instance (even a throwaway one
    built here rather than by Home Assistant), every existing aioresponses
    mock keeps working unchanged.
    """
    monkeypatch.setattr(
        "custom_components.hanchuess.api.async_get_clientsession",
        lambda hass: aiohttp.ClientSession(),
    )


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

async def test_login_success_sets_token(hass):
    client = HanchuessApiClient(hass, BASE_URL)
    with aioresponses() as m:
        m.post(LOGIN, payload={"success": True, "data": "tok-123"})
        token = await client.async_login("user", "pass")
    assert token == "tok-123"
    assert client.token == "tok-123"


async def test_login_failure_returns_none(hass):
    client = HanchuessApiClient(hass, BASE_URL)
    with aioresponses() as m:
        m.post(LOGIN, payload={"success": False, "msg": "bad creds"})
        token = await client.async_login("user", "wrong")
    assert token is None
    assert client.token is None


async def test_login_and_refresh_do_not_log_token(hass, caplog):
    """Debug logs are shared in issues, so the access token must not appear."""
    caplog.set_level(logging.DEBUG, logger="custom_components.hanchuess.api")
    client = HanchuessApiClient(hass, BASE_URL)
    with aioresponses() as m:
        m.post(LOGIN, payload={"success": True, "data": "secret-login-tok"})
        m.post(REFRESH, payload={"success": True, "data": "secret-refresh-tok"})
        await client.async_login("user", "pass")
        await client.async_refresh_token(force=True)
    assert client.token == "secret-refresh-tok"
    assert "secret-login-tok" not in caplog.text
    assert "secret-refresh-tok" not in caplog.text
    assert "/gateway/identify/auth/token" in caplog.text  # still logged, just masked


# ---------------------------------------------------------------------------
# Token refresh
# ---------------------------------------------------------------------------

async def test_refresh_token_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="old")
    with aioresponses() as m:
        m.post(REFRESH, payload={"success": True, "data": "new-tok"})
        new = await client.async_refresh_token(force=True)
    assert new == "new-tok"
    assert client.token == "new-tok"


async def test_refresh_token_code_100_raises_reauth(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="old")
    with aioresponses() as m:
        m.post(REFRESH, payload={"success": False, "code": 100, "msg": "expired"})
        with pytest.raises(ReauthRequired):
            await client.async_refresh_token(force=True)


async def test_refresh_rejected_relogs_in_with_stored_credentials(hass):
    """A 90076 refresh with stored credentials logs in again instead of raising."""
    client = HanchuessApiClient(hass, BASE_URL, token="old")
    client.set_credentials("a", "p")
    client._reauth_triggered = True
    with aioresponses() as m:
        m.post(REFRESH, payload={"success": False, "code": 100, "msg": "90076 : Account or password incorrect!"})
        m.post(LOGIN, payload={"success": True, "data": "relogin-tok"})
        new = await client.async_refresh_token(force=True)
    assert new == "relogin-tok"
    assert client.token == "relogin-tok"
    assert client._reauth_triggered is False


async def test_refresh_rejected_and_relogin_fails_raises_reauth(hass):
    """If the stored credentials no longer work, fall back to the reauth prompt."""
    client = HanchuessApiClient(hass, BASE_URL, token="old")
    client.set_credentials("a", "changed")
    with aioresponses() as m:
        m.post(REFRESH, payload={"success": False, "code": 100, "msg": "expired"})
        m.post(LOGIN, payload={"success": False, "msg": "bad creds"})
        with pytest.raises(ReauthRequired):
            await client.async_refresh_token(force=True)


async def test_login_stores_credentials(hass):
    client = HanchuessApiClient(hass, BASE_URL)
    with aioresponses() as m:
        m.post(LOGIN, payload={"success": True, "data": "tok"})
        await client.async_login("a", "p")
    assert client.has_credentials


async def test_failed_login_does_not_store_credentials(hass):
    client = HanchuessApiClient(hass, BASE_URL)
    with aioresponses() as m:
        m.post(LOGIN, payload={"success": False, "msg": "bad creds"})
        await client.async_login("a", "wrong")
    assert not client.has_credentials


async def test_refresh_token_other_failure_returns_none(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="old")
    with aioresponses() as m:
        m.post(REFRESH, payload={"success": False, "code": 500})
        result = await client.async_refresh_token(force=True)
    assert result is None


def test_should_refresh_token_fresh_is_false(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")  # _token_time = now
    assert client.should_refresh_token() is False


def test_should_refresh_token_stale_is_true(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    client._token_time = 0  # epoch — well past the refresh window
    assert client.should_refresh_token() is True


# ---------------------------------------------------------------------------
# Device list
# ---------------------------------------------------------------------------

async def test_get_devices_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(DEVICE_LIST, payload={"success": True, "data": [{"sn": "SN1"}]})
        devices = await client.async_get_devices()
    assert devices == [{"sn": "SN1"}]


async def test_get_devices_empty_on_unsuccess(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(DEVICE_LIST, payload={"success": False})
        devices = await client.async_get_devices()
    assert devices == []


# ---------------------------------------------------------------------------
# Station detail
# ---------------------------------------------------------------------------

async def test_get_station_detail_success(monkeypatch, hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")

    class _Response:
        status = 200

        async def json(self, content_type=None):
            return {"success": True, "data": {"bmsList": [{"sn": "B1"}, {"sn": "B2"}]}}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Session:
        def post(self, url, **kwargs):
            assert url == STATION_INFO
            assert kwargs["headers"]["appPlat"] == "ha"
            assert kwargs["headers"]["access-token"] == "t"
            assert kwargs["headers"]["locale"] == "en"
            assert "Content-Type" not in kwargs["headers"]
            assert _decrypt_payload(kwargs["data"]) == {"stationId": "ST2503268043IE"}
            return _Response()

    monkeypatch.setattr(
        "custom_components.hanchuess.api.async_get_clientsession",
        lambda hass: _Session(),
    )

    data = await client.async_get_station_detail("ST2503268043IE")
    assert data == {"success": True, "data": {"bmsList": [{"sn": "B1"}, {"sn": "B2"}]}}


async def test_get_station_detail_falls_back_when_station_info_fails(monkeypatch, hass):
    """If stationInfo is unavailable, the old station/detail endpoint is tried."""
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    calls = []
    bodies = {
        STATION_INFO: {"code": 100, "msg": "This API has been deprecated.", "success": False},
        STATION_DETAIL: {"success": True, "data": {"bmsList": [{"sn": "B1"}]}},
    }

    class _Response:
        status = 200

        def __init__(self, body):
            self._body = body

        async def json(self, content_type=None):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Session:
        def post(self, url, **kwargs):
            calls.append(url)
            assert _decrypt_payload(kwargs["data"]) == {"stationId": "ST1"}
            return _Response(bodies[url])

    monkeypatch.setattr(
        "custom_components.hanchuess.api.async_get_clientsession",
        lambda hass: _Session(),
    )

    data = await client.async_get_station_detail("ST1")
    assert calls == [STATION_INFO, STATION_DETAIL]
    assert data["data"]["bmsList"] == [{"sn": "B1"}]


async def test_get_battery_data_success(monkeypatch, hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")

    class _Response:
        status = 200

        async def json(self, content_type=None):
            return {"success": True, "data": {"sn": "B1", "tBat1": "23.5"}}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Session:
        def post(self, url, **kwargs):
            assert url == BMS
            assert kwargs["headers"]["appPlat"] == "ha"
            assert kwargs["headers"]["access-token"] == "t"
            assert kwargs["headers"]["locale"] == "en"
            assert "Content-Type" not in kwargs["headers"]
            assert _decrypt_payload(kwargs["data"]) == {"deviceId": "B1"}
            return _Response()

    monkeypatch.setattr(
        "custom_components.hanchuess.api.async_get_clientsession",
        lambda hass: _Session(),
    )

    data = await client.async_get_battery_data("B1")
    assert data == {"success": True, "data": {"sn": "B1", "tBat1": "23.5"}}


def test_headers_default_locale_is_en(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    headers = client._headers()
    assert headers["locale"] == "en"


def test_headers_zh_locale_is_normalized(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    headers = client._headers("zh-Hans")
    assert headers["locale"] == "zh"


def test_headers_unknown_locale_falls_back_to_en(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    headers = client._headers("fr")
    assert headers["locale"] == "en"


# ---------------------------------------------------------------------------
# Device status / statistics — success, empty, token-expired
# ---------------------------------------------------------------------------

async def test_get_device_status_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(
            STATUS,
            payload={"success": True, "data": {"batSoc": 55, "stationId": "ST2503268043IE"}},
        )
        data = await client.async_get_device_status("SN1")
    assert data == {"batSoc": 55, "stationId": "ST2503268043IE"}


async def test_get_device_status_empty_on_unsuccess(hass):
    """Current contract: an unsuccessful response is indistinguishable from empty."""
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(STATUS, payload={"success": False})
        data = await client.async_get_device_status("SN1")
    assert data == {}


async def test_get_device_status_401_flags_token_expired(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(STATUS, status=401)
        data = await client.async_get_device_status("SN1")
    assert data == {"_token_expired": True}


async def test_get_device_statistics_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(STATISTICS, payload={"success": True, "data": {"load": 12.3}})
        data = await client.async_get_device_statistics("SN1")
    assert data == {"load": 12.3}


# ---------------------------------------------------------------------------
# Menu / iotGet
# ---------------------------------------------------------------------------

async def test_get_menu_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(MENU, payload={"code": 200, "data": {"energy": {}}})
        data = await client.async_get_menu("SN1")
    assert data.get("code") == 200
    assert "data" in data


async def test_get_menu_non_200_returns_empty(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(MENU, payload={"code": 500})
        data = await client.async_get_menu("SN1")
    assert data == {}


async def test_iot_get_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(IOT_GET, payload={"success": True, "data": {"WORK_MODE_CMB": "1"}})
        data = await client.async_iot_get("SN1", "2", ["WORK_MODE_CMB"])
    assert data == {"WORK_MODE_CMB": "1"}


async def test_platform_iot_get_is_sent_as_the_web_console_sends_it(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    # Replies captured from a HESS-HY-S-12K-S; the serial is a placeholder.
    reply = json.loads(
        (Path(__file__).parent / "fixtures/model29/settings.json").read_text(encoding="utf-8")
    )
    with aioresponses() as m:
        m.post(PLATFORM_IOT_GET, payload=reply)
        data = await client.async_platform_iot_get("SN1", "2", ["workMode", "chgSocLmt"])
        ((body, headers),) = _sent(m, PLATFORM_IOT_GET)
    assert data == reply["data"]
    assert body == {"sn": "SN1", "devType": "2", "keys": ["workMode", "chgSocLmt"]}
    assert headers["access-token"] == "t"
    assert headers["appPlat"] == "ha"
    assert headers["timezone"] and headers["timeselected"].startswith("GMT")
    assert "Content-Type" not in headers


async def test_platform_iot_get_tries_the_other_console_headers(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(PLATFORM_IOT_GET, payload={"code": 100, "success": False, "data": "900001"})
        m.post(PLATFORM_IOT_GET, payload={"code": 200, "success": True, "data": {"workMode": "3"}})
        data = await client.async_platform_iot_get("SN1", "2", ["workMode"])
        sent = _sent(m, PLATFORM_IOT_GET)
    assert data == {"workMode": "3"}
    assert [headers["appPlat"] for _, headers in sent] == ["ha", "iess"]


@pytest.mark.parametrize("payload", [
    {"code": 100, "success": False, "data": "900001"},
    {"code": 401, "success": False},
    {"code": 200, "success": True, "data": "900001"},
    {"code": 200, "success": True, "data": None},
])
async def test_platform_iot_get_fails_quietly(hass, caplog, payload):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(PLATFORM_IOT_GET, payload=payload, repeat=True)
        data = await client.async_platform_iot_get("SN1", "2", ["workMode"])
    assert data == {}
    ours = [r for r in caplog.records if r.name.startswith("custom_components.hanchuess")]
    assert [r for r in ours if r.levelno >= logging.WARNING] == []


# ---------------------------------------------------------------------------
# Device control (iotSet)
# ---------------------------------------------------------------------------

async def test_device_control_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(IOT_SET, payload={"success": True, "data": {}})
        result = await client.async_device_control("SN1", "2", {"CHG_PWR_LMT": 3000})
    assert result["success"] is True


async def test_device_control_failure_returns_msg(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(IOT_SET, payload={"success": False, "msg": "rejected"})
        result = await client.async_device_control("SN1", "2", {"CHG_PWR_LMT": 3000})
    assert result == {"success": False, "msg": "rejected"}


async def test_device_control_401_token_expired(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(IOT_SET, status=401)
        result = await client.async_device_control("SN1", "2", {"CHG_PWR_LMT": 3000})
    assert result == {"success": False, "msg": "token_expired"}


# ---------------------------------------------------------------------------
# Fast charge / discharge
# ---------------------------------------------------------------------------

async def test_fast_charge_success(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(FAST, payload={"success": True, "data": {}})
        result = await client.async_fast_charge_discharge("SN1", 2, 3600)
    assert result["success"] is True


async def test_fast_charge_code_100_device_error(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(FAST, payload={"code": 100, "msg": "Device busy"})
        result = await client.async_fast_charge_discharge("SN1", 2, 3600)
    assert result == {"success": False, "msg": "Device busy"}


async def test_fast_charge_401_token_expired(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(FAST, status=401)
        result = await client.async_fast_charge_discharge("SN1", 2, 3600)
    assert result == {"success": False, "msg": "token_expired"}


async def test_fast_charge_request_failed(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(FAST, status=500)  # unexpected status -> _request returns None
        result = await client.async_fast_charge_discharge("SN1", 2, 3600)
    assert result == {"success": False, "msg": "Request failed"}


# ---------------------------------------------------------------------------
# Transport failures (timeout / connection error) collapse to a safe default
# ---------------------------------------------------------------------------

async def test_timeout_returns_empty_device_list(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(DEVICE_LIST, exception=asyncio.TimeoutError())
        devices = await client.async_get_devices()
    assert devices == []


async def test_connection_error_returns_empty_device_list(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(DEVICE_LIST, exception=aiohttp.ClientError())
        devices = await client.async_get_devices()
    assert devices == []


# ---------------------------------------------------------------------------
# Weather Optimize / Octopus strategies (#72)
# ---------------------------------------------------------------------------

WEATHER_READ = f"{BASE_URL}/gateway/platform/weather/queryWeatherAndOctopus"
WEATHER_SAVE = f"{BASE_URL}/gateway/platform/iessWeather/add"
OCTOPUS_READ = f"{BASE_URL}/gateway/platform/weather/queryOctopus"
OCTOPUS_SAVE = f"{BASE_URL}/gateway/platform/octopus/add"


def _sent(m, url):
    """The (decrypted) bodies and headers posted to ``url``."""
    from yarl import URL

    calls = m.requests[("POST", URL(url))]
    return [(_decrypt_payload(c.kwargs["data"]), c.kwargs["headers"]) for c in calls]


@pytest.mark.parametrize("kind,url", [("weather", WEATHER_READ), ("octopus", OCTOPUS_READ)])
async def test_get_strategy_sends_encrypted_pcs_id(hass, kind, url):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    record = {"id": 27482, "sn": "SN1"}
    with aioresponses() as m:
        m.post(url, payload={"code": 200, "success": True, "data": record})
        result = await client.async_get_strategy(kind, "SN1")
        sent = _sent(m, url)
    assert result["data"] == record
    body, headers = sent[0]
    assert body == {"pcsId": "SN1"}  # reads use pcsId; saves use sn
    assert headers["access-token"] == "t"
    assert "Content-Type" not in headers  # text/plain body, as the console sends


async def test_get_strategy_401_marks_token_expired(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(OCTOPUS_READ, status=401)
        result = await client.async_get_strategy("octopus", "SN1")
    assert result == {"_token_expired": True}


@pytest.mark.parametrize("kind,url", [("weather", WEATHER_SAVE), ("octopus", OCTOPUS_SAVE)])
async def test_save_strategy_posts_full_record(hass, kind, url):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    record = {"id": 27482, "sn": "SN1", "confirm": "0", "weatherOpen": "1"}
    with aioresponses() as m:
        m.post(url, payload={"code": 200, "success": True})
        result = await client.async_save_strategy(kind, record)
        sent = _sent(m, url)
    assert result["success"] is True
    assert sent[0][0] == record
    assert "pcsId" not in sent[0][0]


async def test_save_strategy_is_sent_once_on_failure(hass):
    """Each save creates a record, so a failed one is never repeated."""
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(OCTOPUS_SAVE, exception=asyncio.TimeoutError())
        m.post(OCTOPUS_SAVE, payload={"code": 200})  # would be a second record
        result = await client.async_save_strategy("octopus", {"sn": "SN1"})
        sent = _sent(m, OCTOPUS_SAVE)
    assert result == {}
    assert len(sent) == 1


async def test_save_strategy_rejection_not_retried_with_other_headers(hass):
    client = HanchuessApiClient(hass, BASE_URL, token="t")
    with aioresponses() as m:
        m.post(WEATHER_SAVE, payload={"code": 100, "msg": "Invalid"})
        result = await client.async_save_strategy("weather", {"sn": "SN1"})
        sent = _sent(m, WEATHER_SAVE)
    assert result == {"code": 100, "msg": "Invalid"}
    assert len(sent) == 1
