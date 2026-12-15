"""Proxy geolocation helpers shared by API routes and browser launch."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)


COUNTRY_LOCALE_DEFAULTS: dict[str, str] = {
    "AE": "ar-AE",
    "AF": "fa-AF",
    "AL": "sq-AL",
    "AM": "hy-AM",
    "AO": "pt-AO",
    "AR": "es-AR",
    "AT": "de-AT",
    "AU": "en-AU",
    "AZ": "az-AZ",
    "BA": "bs-BA",
    "BD": "bn-BD",
    "BE": "nl-BE",
    "BG": "bg-BG",
    "BH": "ar-BH",
    "BN": "ms-BN",
    "BO": "es-BO",
    "BR": "pt-BR",
    "BY": "ru-BY",
    "CA": "en-CA",
    "CH": "de-CH",
    "CL": "es-CL",
    "CM": "fr-CM",
    "CN": "zh-CN",
    "CO": "es-CO",
    "CR": "es-CR",
    "CY": "el-CY",
    "CZ": "cs-CZ",
    "DE": "de-DE",
    "DK": "da-DK",
    "DO": "es-DO",
    "DZ": "ar-DZ",
    "EC": "es-EC",
    "EE": "et-EE",
    "EG": "ar-EG",
    "ES": "es-ES",
    "ET": "am-ET",
    "FI": "fi-FI",
    "FR": "fr-FR",
    "GB": "en-GB",
    "GE": "ka-GE",
    "GH": "en-GH",
    "GR": "el-GR",
    "GT": "es-GT",
    "HK": "zh-HK",
    "HN": "es-HN",
    "HR": "hr-HR",
    "HU": "hu-HU",
    "ID": "id-ID",
    "IE": "en-IE",
    "IL": "he-IL",
    "IN": "en-IN",
    "IQ": "ar-IQ",
    "IR": "fa-IR",
    "IS": "is-IS",
    "IT": "it-IT",
    "JM": "en-JM",
    "JO": "ar-JO",
    "JP": "ja-JP",
    "KE": "en-KE",
    "KG": "ru-KG",
    "KH": "km-KH",
    "KR": "ko-KR",
    "KW": "ar-KW",
    "KZ": "ru-KZ",
    "LA": "lo-LA",
    "LB": "ar-LB",
    "LK": "en-LK",
    "LT": "lt-LT",
    "LU": "fr-LU",
    "LV": "lv-LV",
    "LY": "ar-LY",
    "MA": "ar-MA",
    "MD": "ro-MD",
    "ME": "sr-ME",
    "MK": "mk-MK",
    "MM": "my-MM",
    "MN": "mn-MN",
    "MO": "zh-MO",
    "MT": "en-MT",
    "MX": "es-MX",
    "MY": "ms-MY",
    "MZ": "pt-MZ",
    "NG": "en-NG",
    "NI": "es-NI",
    "NL": "nl-NL",
    "NO": "nb-NO",
    "NP": "ne-NP",
    "NZ": "en-NZ",
    "OM": "ar-OM",
    "PA": "es-PA",
    "PE": "es-PE",
    "PH": "en-PH",
    "PK": "en-PK",
    "PL": "pl-PL",
    "PR": "es-PR",
    "PT": "pt-PT",
    "PY": "es-PY",
    "QA": "ar-QA",
    "RO": "ro-RO",
    "RS": "sr-RS",
    "RU": "ru-RU",
    "RW": "en-RW",
    "SA": "ar-SA",
    "SE": "sv-SE",
    "SG": "en-SG",
    "SI": "sl-SI",
    "SK": "sk-SK",
    "SN": "fr-SN",
    "SV": "es-SV",
    "TH": "th-TH",
    "TJ": "ru-TJ",
    "TN": "ar-TN",
    "TR": "tr-TR",
    "TT": "en-TT",
    "TW": "zh-TW",
    "TZ": "en-TZ",
    "UA": "uk-UA",
    "UG": "en-UG",
    "US": "en-US",
    "UY": "es-UY",
    "UZ": "uz-UZ",
    "VE": "es-VE",
    "VN": "vi-VN",
    "ZA": "en-ZA",
    "ZM": "en-ZM",
    "ZW": "en-ZW",
}


COUNTRY_TIMEZONE_DEFAULTS: dict[str, str] = {
    "AE": "Asia/Dubai",
    "AR": "America/Argentina/Buenos_Aires",
    "AT": "Europe/Vienna",
    "AU": "Australia/Sydney",
    "BD": "Asia/Dhaka",
    "BE": "Europe/Brussels",
    "BG": "Europe/Sofia",
    "BH": "Asia/Bahrain",
    "BO": "America/La_Paz",
    "BR": "America/Sao_Paulo",
    "CA": "America/Toronto",
    "CH": "Europe/Zurich",
    "CL": "America/Santiago",
    "CN": "Asia/Shanghai",
    "CO": "America/Bogota",
    "CR": "America/Costa_Rica",
    "CZ": "Europe/Prague",
    "DE": "Europe/Berlin",
    "DK": "Europe/Copenhagen",
    "DO": "America/Santo_Domingo",
    "DZ": "Africa/Algiers",
    "EC": "America/Guayaquil",
    "EE": "Europe/Tallinn",
    "EG": "Africa/Cairo",
    "ES": "Europe/Madrid",
    "FI": "Europe/Helsinki",
    "FR": "Europe/Paris",
    "GB": "Europe/London",
    "GE": "Asia/Tbilisi",
    "GR": "Europe/Athens",
    "GT": "America/Guatemala",
    "HK": "Asia/Hong_Kong",
    "HR": "Europe/Zagreb",
    "HU": "Europe/Budapest",
    "ID": "Asia/Jakarta",
    "IE": "Europe/Dublin",
    "IL": "Asia/Jerusalem",
    "IN": "Asia/Kolkata",
    "IT": "Europe/Rome",
    "JO": "Asia/Amman",
    "JP": "Asia/Tokyo",
    "KE": "Africa/Nairobi",
    "KH": "Asia/Phnom_Penh",
    "KR": "Asia/Seoul",
    "KW": "Asia/Kuwait",
    "KZ": "Asia/Almaty",
    "LA": "Asia/Vientiane",
    "LK": "Asia/Colombo",
    "LT": "Europe/Vilnius",
    "LU": "Europe/Luxembourg",
    "LV": "Europe/Riga",
    "MA": "Africa/Casablanca",
    "MM": "Asia/Yangon",
    "MN": "Asia/Ulaanbaatar",
    "MO": "Asia/Macau",
    "MX": "America/Mexico_City",
    "MY": "Asia/Kuala_Lumpur",
    "NG": "Africa/Lagos",
    "NL": "Europe/Amsterdam",
    "NO": "Europe/Oslo",
    "NP": "Asia/Kathmandu",
    "NZ": "Pacific/Auckland",
    "OM": "Asia/Muscat",
    "PA": "America/Panama",
    "PE": "America/Lima",
    "PH": "Asia/Manila",
    "PK": "Asia/Karachi",
    "PL": "Europe/Warsaw",
    "PR": "America/Puerto_Rico",
    "PT": "Europe/Lisbon",
    "PY": "America/Asuncion",
    "QA": "Asia/Qatar",
    "RO": "Europe/Bucharest",
    "RS": "Europe/Belgrade",
    "RU": "Europe/Moscow",
    "SA": "Asia/Riyadh",
    "SE": "Europe/Stockholm",
    "SG": "Asia/Singapore",
    "SI": "Europe/Ljubljana",
    "SK": "Europe/Bratislava",
    "TH": "Asia/Bangkok",
    "TR": "Europe/Istanbul",
    "TW": "Asia/Taipei",
    "UA": "Europe/Kyiv",
    "US": "America/New_York",
    "UY": "America/Montevideo",
    "UZ": "Asia/Tashkent",
    "VE": "America/Caracas",
    "VN": "Asia/Ho_Chi_Minh",
    "ZA": "Africa/Johannesburg",
}


def suggested_timezone(country_code: str | None) -> str | None:
    return COUNTRY_TIMEZONE_DEFAULTS.get(str(country_code or "").upper())


class ProxyGeoError(RuntimeError):
    pass


# httpx bounds connecting and reading, but not the SOCKS5 handshake: a proxy
# that accepts the connection and never answers its CONNECT request would
# keep a lookup waiting forever. Every request through a proxy gets this cap.
PROXY_REQUEST_SECONDS = 15.0


def suggested_locale(country_code: str | None) -> str | None:
    return COUNTRY_LOCALE_DEFAULTS.get(str(country_code or "").upper())


def _coordinate(value: Any, limit: float) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if -limit <= number <= limit else None


def _with_coordinates(data: dict[str, Any], latitude: Any, longitude: Any) -> dict[str, Any]:
    lat = _coordinate(latitude, 90)
    lon = _coordinate(longitude, 180)
    if lat is not None and lon is not None:
        data["latitude"] = lat
        data["longitude"] = lon
    return data


def _with_locale(data: dict[str, Any]) -> dict[str, Any]:
    data["suggested_locale"] = suggested_locale(data.get("country_code"))
    return data


async def _fetch_ip_api(client: httpx.AsyncClient) -> dict[str, Any]:
    resp = await client.get(
        "http://ip-api.com/json/",
        params={
            "fields": "status,message,query,country,countryCode,regionName,city,lat,lon,timezone,isp,org,as",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "success":
        raise ProxyGeoError(str(data.get("message") or "ip-api lookup failed"))
    return _with_locale(_with_coordinates({
        "ip": data.get("query"),
        "country": data.get("country"),
        "country_code": data.get("countryCode"),
        "region": data.get("regionName"),
        "city": data.get("city"),
        "timezone": data.get("timezone"),
        "org": data.get("org") or data.get("isp"),
        "asn": str(data.get("as")) if data.get("as") is not None else None,
        "source": "ip-api.com",
    }, data.get("lat"), data.get("lon")))


async def _fetch_ipwho(client: httpx.AsyncClient) -> dict[str, Any]:
    resp = await client.get("https://ipwho.is/")
    resp.raise_for_status()
    data = resp.json()
    if data.get("success") is False:
        raise ProxyGeoError(str(data.get("message") or "ipwho lookup failed"))
    timezone = data.get("timezone")
    if isinstance(timezone, dict):
        timezone = timezone.get("id")
    connection = data.get("connection") if isinstance(data.get("connection"), dict) else {}
    return _with_locale(_with_coordinates({
        "ip": data.get("ip"),
        "country": data.get("country"),
        "country_code": data.get("country_code"),
        "region": data.get("region"),
        "city": data.get("city"),
        "timezone": timezone,
        "org": connection.get("org") or connection.get("isp"),
        "asn": str(connection.get("asn")) if connection.get("asn") is not None else None,
        "source": "ipwho.is",
    }, data.get("latitude"), data.get("longitude")))


async def _fetch_ipapi(client: httpx.AsyncClient) -> dict[str, Any]:
    resp = await client.get("https://ipapi.co/json/")
    resp.raise_for_status()
    data = resp.json()
    if data.get("error") or not data.get("ip"):
        raise ProxyGeoError(str(data.get("reason") or "ipapi.co lookup failed"))
    return _with_locale(_with_coordinates({
        "ip": data.get("ip"),
        "country": data.get("country_name"),
        "country_code": data.get("country_code"),
        "region": data.get("region"),
        "city": data.get("city"),
        "timezone": data.get("timezone"),
        "org": data.get("org"),
        "asn": str(data.get("asn")) if data.get("asn") is not None else None,
        "source": "ipapi.co",
    }, data.get("latitude"), data.get("longitude")))


async def _fetch_ipinfo(client: httpx.AsyncClient) -> dict[str, Any]:
    resp = await client.get("https://ipinfo.io/json")
    resp.raise_for_status()
    data = resp.json()
    latitude, _, longitude = str(data.get("loc") or "").partition(",")
    return _with_locale(_with_coordinates({
        "ip": data.get("ip"),
        "country": data.get("country"),
        "country_code": data.get("country"),
        "region": data.get("region"),
        "city": data.get("city"),
        "timezone": data.get("timezone"),
        "org": data.get("org"),
        "asn": str(data.get("org")) if data.get("org") is not None else None,
        "source": "ipinfo.io",
    }, latitude, longitude))


async def _fetch_ipwhois_app(client: httpx.AsyncClient) -> dict[str, Any]:
    resp = await client.get("https://ipwhois.app/json/")
    resp.raise_for_status()
    data = resp.json()
    if data.get("success") is False:
        raise ProxyGeoError(str(data.get("message") or "ipwhois.app lookup failed"))
    return _with_locale(_with_coordinates({
        "ip": data.get("ip"),
        "country": data.get("country"),
        "country_code": data.get("country_code"),
        "region": data.get("region"),
        "city": data.get("city"),
        "timezone": data.get("timezone"),
        "org": data.get("org") or data.get("isp"),
        "asn": str(data.get("asn")) if data.get("asn") is not None else None,
        "source": "ipwhois.app",
    }, data.get("latitude"), data.get("longitude")))


# Which database answers behind each lookup site. ipwho.is and ipwhois.app
# are both ipwhois.io: counted as two votes they could outvote the other
# sites with one database's answer (measured: Washington vs Los Angeles,
# and anti-fraud services that use the other databases flagged the
# mismatched timezone as a VPN).
_DATABASE_OF = {"ipwho.is": "ipwhois.io", "ipwhois.app": "ipwhois.io"}
MAXMIND_SOURCE = "MaxMind GeoLite2"
# Ties go to the database anti-fraud services use most.
_DATABASE_PREFERENCE = (MAXMIND_SOURCE, "ipinfo.io", "ip-api.com", "ipapi.co", "ipwhois.io")


def _database(result: dict[str, Any]) -> str:
    source = str(result.get("source") or "")
    return _DATABASE_OF.get(source, source)


def _preference(database: str) -> int:
    return _DATABASE_PREFERENCE.index(database) if database in _DATABASE_PREFERENCE else len(_DATABASE_PREFERENCE)


def _choose_geo_result(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Choose the timezone most distinct databases agree on (one vote each)."""
    if not results:
        raise ProxyGeoError("proxy geo lookup failed")

    by_database: dict[str, dict[str, Any]] = {}
    for result in results:
        by_database.setdefault(_database(result), result)
    voters = {db: result for db, result in by_database.items() if result.get("timezone")}
    if not voters:
        return results[0]

    votes = Counter(str(result["timezone"]) for result in voters.values())
    best_rank = {
        timezone: min(_preference(db) for db, result in voters.items() if result["timezone"] == timezone)
        for timezone in votes
    }
    chosen_timezone = min(votes, key=lambda tz: (-votes[tz], best_rank[tz]))
    agreeing = sorted(
        (db for db, result in voters.items() if result["timezone"] == chosen_timezone),
        key=_preference,
    )
    # The local database knows no ISP; show an online site's answer when one agrees,
    # and if MaxMind won a tie alone, still preserve the online ISP/ASN metadata.
    base_db = next((db for db in agreeing if db != MAXMIND_SOURCE), agreeing[0])
    chosen = dict(voters[base_db])
    if not chosen.get("org"):
        for candidate in results:
            if candidate.get("source") != MAXMIND_SOURCE and (candidate.get("org") or candidate.get("asn")):
                chosen["org"] = chosen.get("org") or candidate.get("org")
                chosen["asn"] = chosen.get("asn") or candidate.get("asn")
                break
    chosen["source"] = "majority: " + ", ".join(agreeing)
    return chosen


def _local_geoip_path() -> Path | None:
    """The GeoLite2-City database the cloakbrowser package keeps, if it is there.

    Only read: downloading it is the package's job (on its own schedule).
    """
    try:
        from cloakbrowser.config import get_cache_dir
    except ImportError:
        return None
    path = get_cache_dir() / "geoip" / "GeoLite2-City.mmdb"
    return path if path.is_file() else None


_READER: Any = None
_READER_PATH: Path | None = None


def _maxmind_lookup(ip: str) -> dict[str, Any] | None:
    """MaxMind's answer for ``ip`` from the local database; None if unavailable."""
    global _READER, _READER_PATH
    path = _local_geoip_path()
    if path is None:
        return None
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if address.is_private or address.is_loopback:
        return None
    try:
        import geoip2.database

        if _READER is None or _READER_PATH != path:
            _READER = geoip2.database.Reader(str(path))
            _READER_PATH = path
        city = _READER.city(ip)
    except Exception as exc:  # missing package, unreadable file, unknown address
        logger.debug("Local GeoIP lookup failed for %s: %s", ip, exc)
        return None
    if not city.location.time_zone:
        return None
    return _with_locale(_with_coordinates({
        "ip": ip,
        "country": city.country.name,
        "country_code": city.country.iso_code,
        "region": city.subdivisions.most_specific.name,
        "city": city.city.name,
        "timezone": city.location.time_zone,
        "org": None,
        "asn": None,
        "source": MAXMIND_SOURCE,
    }, city.location.latitude, city.location.longitude))


def exit_ip_spread(results: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """Every exit IP the lookup sites saw, and whether the exit rotates.

    The sites are asked one after another over separate connections, so a
    proxy that hands out a new address per connection shows several IPs.
    A dual-stack direct connection legitimately shows one IPv4 and one IPv6
    address, so only a second address of the same family counts.
    """
    ips = sorted({str(result["ip"]) for result in results if result.get("ip")})
    families: Counter[int] = Counter()
    for ip in ips:
        try:
            families[ipaddress.ip_address(ip).version] += 1
        except ValueError:
            continue
    return ips, any(count > 1 for count in families.values())


def _ip_version(value: Any) -> int | None:
    if not value:
        return None
    try:
        return ipaddress.ip_address(str(value)).version
    except ValueError:
        return None


FAST_SECOND_VOTE_GRACE_SECONDS = 0.06
FAST_IPV4_PREFER_SECONDS = 0.60


async def fetch_proxy_geo(proxy: str | None, *, fast: bool = False) -> dict[str, Any]:
    """Query external GeoIP providers for ``proxy``'s exit IP, timezone, and locale.

    When ``fast=True`` (used during browser launch), all providers race in
    parallel. To prevent dual-stack exits from randomly locking WebRTC to IPv6,
    an IPv4 answer is preferred (waiting briefly if an IPv6 answer arrives first),
    and single-connection samples are tagged with ``single_sample=True`` so
    previously detected ``rotating_ip`` warnings are not overwritten.
    """
    errors: list[str] = []
    async with httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(12.0, connect=8.0),
        follow_redirects=True,
    ) as client:
        results: list[dict[str, Any]] = []
        providers = (
            _fetch_ipinfo,
            _fetch_ip_api,
            _fetch_ipwho,
            _fetch_ipwhois_app,
            _fetch_ipapi,
        )

        async def ask(provider) -> tuple[dict[str, Any] | None, str | None]:
            try:
                return await asyncio.wait_for(provider(client), PROXY_REQUEST_SECONDS), None
            except asyncio.TimeoutError:
                return None, f"{provider.__name__}: no answer in {PROXY_REQUEST_SECONDS:.0f} s"
            except (httpx.HTTPError, ValueError, ProxyGeoError) as exc:
                return None, f"{provider.__name__}: {type(exc).__name__}"

        if not fast:
            # All sites at once: the slowest one sets the time, not their sum.
            # Each still uses its own connection, so a rotating exit shows up.
            for result, error in await asyncio.gather(*(ask(provider) for provider in providers)):
                if result is not None:
                    results.append(result)
                if error is not None:
                    errors.append(error)
        else:
            pending: set[asyncio.Task[tuple[dict[str, Any] | None, str | None]]] = {
                asyncio.create_task(ask(provider)) for provider in providers
            }
            local_fast: dict[str, Any] | None = None
            first_v6_mono: float | None = None
            try:
                while pending:
                    wait_timeout: float | None = None
                    if first_v6_mono is not None:
                        remaining = FAST_IPV4_PREFER_SECONDS - (asyncio.get_running_loop().time() - first_v6_mono)
                        if remaining <= 0:
                            break
                        wait_timeout = remaining
                    done, pending = await asyncio.wait(
                        pending,
                        timeout=wait_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        break
                    for task in done:
                        result, error = task.result()
                        if result is not None:
                            results.append(result)
                            if result.get("ip") and (local_fast is None or _ip_version(result["ip"]) == 4):
                                looked = _maxmind_lookup(str(result["ip"]))
                                if looked is not None:
                                    local_fast = looked
                        if error is not None:
                            errors.append(error)

                    has_tz = local_fast is not None or any(r.get("timezone") for r in results)
                    if not (results and has_tz):
                        continue

                    has_ipv4 = any(_ip_version(r.get("ip")) == 4 for r in results)
                    if has_ipv4:
                        if pending and len(results) < 2 and FAST_SECOND_VOTE_GRACE_SECONDS > 0:
                            extra_done, pending = await asyncio.wait(
                                pending, timeout=FAST_SECOND_VOTE_GRACE_SECONDS
                            )
                            for task in extra_done:
                                result, error = task.result()
                                if result is not None:
                                    results.append(result)
                                if error is not None:
                                    errors.append(error)
                        break
                    if first_v6_mono is None:
                        first_v6_mono = asyncio.get_running_loop().time()
            finally:
                if pending:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

    if results:
        exit_ips, rotating = exit_ip_spread(results)
        # Prefer IPv4 as the canonical exit IP on dual-stack connections so
        # --fingerprint-webrtc-ip aligns with standard IPv4 web traffic.
        v4_ips = [str(r["ip"]) for r in results if _ip_version(r.get("ip")) == 4]
        all_ips = [str(r["ip"]) for r in results if r.get("ip")]
        preferred_pool = v4_ips or all_ips
        canonical_ip = Counter(preferred_pool).most_common(1)[0][0] if preferred_pool else None
        local = _maxmind_lookup(canonical_ip) if canonical_ip else None
        chosen = _choose_geo_result([*results, local] if local else results)
        if canonical_ip:
            chosen["ip"] = canonical_ip
        chosen["exit_ips"], chosen["rotating_ip"] = exit_ips, rotating
        if fast:
            family_samples = Counter(_ip_version(r.get("ip")) for r in results if _ip_version(r.get("ip")))
            chosen["single_sample"] = bool(not rotating and max(family_samples.values(), default=0) < 2)
        return chosen

    raise ProxyGeoError("出口 IP 查询站全部没有回答（" + "; ".join(errors) + "）")
