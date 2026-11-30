from __future__ import annotations

import enum
import logging
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, Union

import asyncio

import aiohttp
import pytz
from aiohttp import ClientError

from custom_components.entsoe.const import DEFAULT_PERIOD
from custom_components.entsoe.utils import get_interval_minutes
from .utils import bucket_time

_LOGGER = logging.getLogger(__name__)
API_URLS = ["https://web-api.tp.entsoe.eu/api", "https://external-api.tp.entsoe.eu/api"]
DATETIMEFORMAT = "%Y%m%d%H00"

# ENTSO-e API timeout settings, timeouts are pretty lax because the API can be slow
API_TIMEOUT_TOTAL = 60  # seconds per request attempt
API_TIMEOUT_CONNECT = 10  # seconds to establish the connection
API_RETRIES = 2  # attempts per host, skipped for 401 and timeouts
API_RETRY_BACKOFF = 2  # seconds between attempts
API_BUDGET_MARGIN = 30  # slack on top of the per-host timeouts, for retries, XML parsing and scheduling
API_TOTAL_BUDGET = API_TIMEOUT_TOTAL * len(API_URLS) + API_BUDGET_MARGIN # total budget (also used in coordinator.py)

class EntsoeException(Exception):
    pass

class EntsoeClient:

    def __init__(self, api_key: str, period: str = DEFAULT_PERIOD) -> None:
        if api_key == "":
            raise TypeError("API key cannot be empty")
        self.api_key = api_key
        self.configuration_period = period

    async def _base_request(
            self, params: Dict, start: datetime, end: datetime
    ) -> str:

        base_params = {
            "securityToken": self.api_key,
            "periodStart": start.strftime(DATETIMEFORMAT),
            "periodEnd": end.strftime(DATETIMEFORMAT),
        }
        params.update(base_params)

        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT_TOTAL, connect=API_TIMEOUT_CONNECT)
        last_error = None
        for url in API_URLS:
            for attempt in range(API_RETRIES):
                _LOGGER.debug(f"Performing request to {url} with params { {**params, 'securityToken': '***'} }")
                try:
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        response = await session.get(url=url, params=params, raise_for_status=True)
                        return await response.text()
                except aiohttp.ClientResponseError as e:
                    if e.status == 401:
                        raise  # Don't retry on auth failures
                    last_error = e
                except asyncio.TimeoutError as e:
                    # Hanging host: retrying it is pointless, try the next URL
                    # NOTE: keep this above "except ClientError", aiohttp's ServerTimeoutError subclasses both
                    _LOGGER.info(f"Request to {url} timed out after {API_TIMEOUT_TOTAL}s, trying next endpoint")
                    last_error = e
                    break
                except ClientError as e:
                    last_error = e

                # aiohttp embeds the full URL, so strip off the token before printing it in the logs
                _LOGGER.info(
                    f"Request to {url} failed (attempt {attempt + 1}/{API_RETRIES}): "
                    f"{str(last_error).replace(self.api_key, '***')}"
                )
                if attempt + 1 < API_RETRIES:
                    await asyncio.sleep(API_RETRY_BACKOFF)

        raise EntsoeException(f"All ENTSO-e API endpoints failed: {str(last_error).replace(self.api_key, '***')}")

    def _remove_namespace(self, tree):
        """Remove namespaces in the passed XML tree for easier tag searching."""
        for elem in tree.iter():
            # Remove the namespace if present
            if "}" in elem.tag:
                elem.tag = elem.tag.split("}", 1)[1]
        return tree

    async def query_day_ahead_prices(
            self, country_code: Union[Area, str], start: datetime, end: datetime
    ) -> dict:
        """
        Parameters
        ----------
        country_code : Area|str
        start : datetime
        end : datetime

        Returns
        -------
        str
        """
        area = Area[country_code.upper()]
        params = {
            "documentType": "A44",
            "in_Domain": area.code,
            "out_Domain": area.code,
        }
        response_text = await self._base_request(params=params, start=start, end=end)

        try:
            series = self.parse_price_document(response_text)
            return dict(sorted(series.items()))

        except Exception as exc:
            _LOGGER.debug(
                f"Failed to parse response content error: {exc} content:{response_text[:500]}"
            )
            raise exc

    # lets process the received document
    def parse_price_document(self, document: str) -> dict:

        root = self._remove_namespace(ET.fromstring(document))
        _LOGGER.debug(f"content: {root}")
        series = {}

        # for all given timeseries in this response
        # There may be overlapping times in the repsonse. For now we skip timeseries which we already processed
        for timeseries in root.findall(".//TimeSeries"):
            # For germany, discard if sequence != 1
            out_domain_elem = timeseries.find(".//out_Domain.mRID")
            if out_domain_elem is not None and out_domain_elem.text == Area['DE_LU'].code:
                sequence = timeseries.find(".//classificationSequence_AttributeInstanceComponent.position")
                if sequence is not None  and sequence.text != '1':
                    continue
            
            # for all periods in this timeseries.....-> we still asume the time intervals do not overlap, and are in sequence
            for period in timeseries.findall(".//Period"):
                # there can be different resolutions for each period (BE casus in which historical is quarterly and future is hourly)
                resolution = period.find(".//resolution").text

                # for now supporting 60 and 15 minutes resolutions (ISO8601 defined)
                if resolution == "PT60M" or resolution == "PT1H":
                    resolution = "PT60M"
                elif resolution != "PT15M":
                    continue

                response_start = period.find(".//timeInterval/start").text
                start_time = (
                    datetime.strptime(response_start, "%Y-%m-%dT%H:%MZ")
                    .replace(tzinfo=pytz.UTC)
                    .astimezone()
                )
                start_time = start_time.replace(minute=0)  # ensure we start from the whole hour

                response_end = period.find(".//timeInterval/end").text
                end_time = (
                    datetime.strptime(response_end, "%Y-%m-%dT%H:%MZ")
                    .replace(tzinfo=pytz.UTC)
                    .astimezone()
                )
                _LOGGER.debug(
                    f"Period found is from {start_time} till {end_time} with resolution {resolution}"
                )
                if start_time in series:
                    _LOGGER.debug(
                        "We found a duplicate period in the response, possibly with another resolution. We skip this period"
                    )
                    continue

                # Parse the resolution, we only support the 'PTxM' format
                interval = get_interval_minutes(resolution)
                data = self.process_points(period, start_time, interval)
                if resolution != self.configuration_period:
                    _LOGGER.debug(
                        f"Got {interval} minutes interval prices, but period is configured on {self.configuration_period} minutes. Averaging data into intervals of {self.configuration_period} minutes."
                    )
                    data = self.average_to_interval(
                        data,
                        expected_interval=get_interval_minutes(
                            self.configuration_period
                        ),
                    )
                series.update(data)
        return series

    # processing hourly prices info -> thats easy
    def process_points(
            self, period: ET.Element, start_time: datetime, interval: int
    ) -> dict:
        _LOGGER.debug(f"Processing prices based on interval {interval} minutes")
        # Extract (position, price) pairs
        points = sorted(
            (int(p.findtext(".//position")), float(p.findtext(".//price.amount")))
            for p in period.findall(".//Point")
        )
        if not points:
            return {}

        data = {}
        last_price = None
        for pos in range(points[0][0], points[-1][0] + 1):
            if points and pos == points[0][0]:
                last_price = points.pop(0)[1]
            data[start_time + timedelta(minutes=(pos - 1) * interval)] = last_price

        return data

    def average_to_interval(self, data: dict, expected_interval: int) -> dict:
        """
        Average prices into the expected interval buckets

        args:
            data: The data to average
            expected_interval: The interval in minutes after transformation (e.g. 30, 60)
        """

        # Create buckets of expected_interval
        by_hour = defaultdict(list)
        for timestamp, price in data.items():
            bucket = bucket_time(timestamp, expected_interval)
            by_hour[bucket].append(price)

        # Calculate the average for each bucket
        return {
            hour: round(sum(prices) / len(prices), 2)
            for hour, prices in by_hour.items()
        }


class Area(enum.Enum):
    """
    ENUM containing 3 things about an Area: CODE, Meaning, Timezone
    """

    def __new__(cls, *args, **kwds):
        obj = object.__new__(cls)
        obj._value_ = args[0]
        return obj

    # ignore the first param since it's already set by __new__
    def __init__(self, _: str, meaning: str, tz: str):
        self._meaning = meaning
        self._tz = tz

    def __str__(self):
        return self.value

    @property
    def meaning(self):
        return self._meaning

    @property
    def tz(self):
        return self._tz

    @property
    def code(self):
        return self.value

    @classmethod
    def has_code(cls, code: str) -> bool:
        return code in cls.__members__

    # List taken directly from the API Docs
    DE_50HZ = (
        "10YDE-VE-------2",
        "50Hertz CA, DE(50HzT) BZA",
        "Europe/Berlin",
    )
    AL = (
        "10YAL-KESH-----5",
        "Albania, OST BZ / CA / MBA",
        "Europe/Tirane",
    )
    DE_AMPRION = (
        "10YDE-RWENET---I",
        "Amprion CA",
        "Europe/Berlin",
    )
    AT = (
        "10YAT-APG------L",
        "Austria, APG BZ / CA / MBA",
        "Europe/Vienna",
    )
    BY = (
        "10Y1001A1001A51S",
        "Belarus BZ / CA / MBA",
        "Europe/Minsk",
    )
    BE = (
        "10YBE----------2",
        "Belgium, Elia BZ / CA / MBA",
        "Europe/Brussels",
    )
    BA = (
        "10YBA-JPCC-----D",
        "Bosnia Herzegovina, NOS BiH BZ / CA / MBA",
        "Europe/Sarajevo",
    )
    BG = (
        "10YCA-BULGARIA-R",
        "Bulgaria, ESO BZ / CA / MBA",
        "Europe/Sofia",
    )
    CZ_DE_SK = (
        "10YDOM-CZ-DE-SKK",
        "BZ CZ+DE+SK BZ / BZA",
        "Europe/Prague",
    )
    HR = (
        "10YHR-HEP------M",
        "Croatia, HOPS BZ / CA / MBA",
        "Europe/Zagreb",
    )
    CWE = (
        "10YDOM-REGION-1V",
        "CWE Region",
        "Europe/Brussels",
    )
    CY = (
        "10YCY-1001A0003J",
        "Cyprus, Cyprus TSO BZ / CA / MBA",
        "Asia/Nicosia",
    )
    CZ = (
        "10YCZ-CEPS-----N",
        "Czech Republic, CEPS BZ / CA/ MBA",
        "Europe/Prague",
    )
    DE_AT_LU = (
        "10Y1001A1001A63L",
        "DE-AT-LU BZ",
        "Europe/Berlin",
    )
    DE_LU = (
        "10Y1001A1001A82H",
        "DE-LU BZ / MBA",
        "Europe/Berlin",
    )
    DK = (
        "10Y1001A1001A65H",
        "Denmark",
        "Europe/Copenhagen",
    )
    DK_1 = (
        "10YDK-1--------W",
        "DK1 BZ / MBA",
        "Europe/Copenhagen",
    )
    DK_1_NO_1 = (
        "46Y000000000007M",
        "DK1 NO1 BZ",
        "Europe/Copenhagen",
    )
    DK_2 = (
        "10YDK-2--------M",
        "DK2 BZ / MBA",
        "Europe/Copenhagen",
    )
    DK_CA = (
        "10Y1001A1001A796",
        "Denmark, Energinet CA",
        "Europe/Copenhagen",
    )
    EE = (
        "10Y1001A1001A39I",
        "Estonia, Elering BZ / CA / MBA",
        "Europe/Tallinn",
    )
    FI = (
        "10YFI-1--------U",
        "Finland, Fingrid BZ / CA / MBA",
        "Europe/Helsinki",
    )
    MK = (
        "10YMK-MEPSO----8",
        "Former Yugoslav Republic of Macedonia, MEPSO BZ / CA / MBA",
        "Europe/Skopje",
    )
    FR = (
        "10YFR-RTE------C",
        "France, RTE BZ / CA / MBA",
        "Europe/Paris",
    )
    DE = "10Y1001A1001A83F", "Germany", "Europe/Berlin"
    GR = (
        "10YGR-HTSO-----Y",
        "Greece, IPTO BZ / CA/ MBA",
        "Europe/Athens",
    )
    HU = (
        "10YHU-MAVIR----U",
        "Hungary, MAVIR CA / BZ / MBA",
        "Europe/Budapest",
    )
    IS = (
        "IS",
        "Iceland",
        "Atlantic/Reykjavik",
    )
    IE_SEM = (
        "10Y1001A1001A59C",
        "Ireland (SEM) BZ / MBA",
        "Europe/Dublin",
    )
    IE = (
        "10YIE-1001A00010",
        "Ireland, EirGrid CA",
        "Europe/Dublin",
    )
    IT = (
        "10YIT-GRTN-----B",
        "Italy, IT CA / MBA",
        "Europe/Rome",
    )
    IT_SACO_AC = (
        "10Y1001A1001A885",
        "Italy_Saco_AC",
        "Europe/Rome",
    )
    IT_CALA = (
        "10Y1001C--00096J",
        "IT-Calabria BZ",
        "Europe/Rome",
    )
    IT_SACO_DC = (
        "10Y1001A1001A893",
        "Italy_Saco_DC",
        "Europe/Rome",
    )
    IT_BRNN = (
        "10Y1001A1001A699",
        "IT-Brindisi BZ",
        "Europe/Rome",
    )
    IT_CNOR = (
        "10Y1001A1001A70O",
        "IT-Centre-North BZ",
        "Europe/Rome",
    )
    IT_CSUD = (
        "10Y1001A1001A71M",
        "IT-Centre-South BZ",
        "Europe/Rome",
    )
    IT_FOGN = (
        "10Y1001A1001A72K",
        "IT-Foggia BZ",
        "Europe/Rome",
    )
    IT_GR = (
        "10Y1001A1001A66F",
        "IT-GR BZ",
        "Europe/Rome",
    )
    IT_MACRO_NORTH = (
        "10Y1001A1001A84D",
        "IT-MACROZONE NORTH MBA",
        "Europe/Rome",
    )
    IT_MACRO_SOUTH = (
        "10Y1001A1001A85B",
        "IT-MACROZONE SOUTH MBA",
        "Europe/Rome",
    )
    IT_MALTA = (
        "10Y1001A1001A877",
        "IT-Malta BZ",
        "Europe/Rome",
    )
    IT_NORD = (
        "10Y1001A1001A73I",
        "IT-North BZ",
        "Europe/Rome",
    )
    IT_NORD_AT = (
        "10Y1001A1001A80L",
        "IT-North-AT BZ",
        "Europe/Rome",
    )
    IT_NORD_CH = (
        "10Y1001A1001A68B",
        "IT-North-CH BZ",
        "Europe/Rome",
    )
    IT_NORD_FR = (
        "10Y1001A1001A81J",
        "IT-North-FR BZ",
        "Europe/Rome",
    )
    IT_NORD_SI = (
        "10Y1001A1001A67D",
        "IT-North-SI BZ",
        "Europe/Rome",
    )
    IT_PRGP = (
        "10Y1001A1001A76C",
        "IT-Priolo BZ",
        "Europe/Rome",
    )
    IT_ROSN = (
        "10Y1001A1001A77A",
        "IT-Rossano BZ",
        "Europe/Rome",
    )
    IT_SARD = (
        "10Y1001A1001A74G",
        "IT-Sardinia BZ",
        "Europe/Rome",
    )
    IT_SICI = (
        "10Y1001A1001A75E",
        "IT-Sicily BZ",
        "Europe/Rome",
    )
    IT_SUD = (
        "10Y1001A1001A788",
        "IT-South BZ",
        "Europe/Rome",
    )
    RU_KGD = (
        "10Y1001A1001A50U",
        "Kaliningrad BZ / CA / MBA",
        "Europe/Kaliningrad",
    )
    LV = (
        "10YLV-1001A00074",
        "Latvia, AST BZ / CA / MBA",
        "Europe/Riga",
    )
    LT = (
        "10YLT-1001A0008Q",
        "Lithuania, Litgrid BZ / CA / MBA",
        "Europe/Vilnius",
    )
    LU = (
        "10YLU-CEGEDEL-NQ",
        "Luxembourg, CREOS CA",
        "Europe/Luxembourg",
    )
    LU_BZN = (
        "10Y1001A1001A82H",
        "Luxembourg",
        "Europe/Luxembourg",
    )
    MT = (
        "10Y1001A1001A93C",
        "Malta, Malta BZ / CA / MBA",
        "Europe/Malta",
    )
    ME = (
        "10YCS-CG-TSO---S",
        "Montenegro, CGES BZ / CA / MBA",
        "Europe/Podgorica",
    )
    GB = (
        "10YGB----------A",
        "National Grid BZ / CA/ MBA",
        "Europe/London",
    )
    GE = (
        "10Y1001A1001B012",
        "Georgia",
        "Asia/Tbilisi",
    )
    GB_IFA = (
        "10Y1001C--00098F",
        "GB(IFA) BZN",
        "Europe/London",
    )
    GB_IFA2 = (
        "17Y0000009369493",
        "GB(IFA2) BZ",
        "Europe/London",
    )
    GB_ELECLINK = (
        "11Y0-0000-0265-K",
        "GB(ElecLink) BZN",
        "Europe/London",
    )
    UK = (
        "10Y1001A1001A92E",
        "United Kingdom",
        "Europe/London",
    )
    NL = (
        "10YNL----------L",
        "Netherlands, TenneT NL BZ / CA/ MBA",
        "Europe/Amsterdam",
    )
    NO_1 = (
        "10YNO-1--------2",
        "NO1 BZ / MBA",
        "Europe/Oslo",
    )
    NO_1A = (
        "10Y1001A1001A64J",
        "NO1 A BZ",
        "Europe/Oslo",
    )
    NO_2 = (
        "10YNO-2--------T",
        "NO2 BZ / MBA",
        "Europe/Oslo",
    )
    NO_2_NSL = (
        "50Y0JVU59B4JWQCU",
        "NO2 NSL BZ / MBA",
        "Europe/Oslo",
    )
    NO_2A = (
        "10Y1001C--001219",
        "NO2 A BZ",
        "Europe/Oslo",
    )
    NO_3 = (
        "10YNO-3--------J",
        "NO3 BZ / MBA",
        "Europe/Oslo",
    )
    NO_4 = (
        "10YNO-4--------9",
        "NO4 BZ / MBA",
        "Europe/Oslo",
    )
    NO_5 = (
        "10Y1001A1001A48H",
        "NO5 BZ / MBA",
        "Europe/Oslo",
    )
    NO = (
        "10YNO-0--------C",
        "Norway, Norway MBA, Stattnet CA",
        "Europe/Oslo",
    )
    PL_CZ = (
        "10YDOM-1001A082L",
        "PL-CZ BZA / CA",
        "Europe/Warsaw",
    )
    PL = (
        "10YPL-AREA-----S",
        "Poland, PSE SA BZ / BZA / CA / MBA",
        "Europe/Warsaw",
    )
    PT = (
        "10YPT-REN------W",
        "Portugal, REN BZ / CA / MBA",
        "Europe/Lisbon",
    )
    MD = (
        "10Y1001A1001A990",
        "Republic of Moldova, Moldelectica BZ/CA/MBA",
        "Europe/Chisinau",
    )
    RO = (
        "10YRO-TEL------P",
        "Romania, Transelectrica BZ / CA/ MBA",
        "Europe/Bucharest",
    )
    RU = (
        "10Y1001A1001A49F",
        "Russia BZ / CA / MBA",
        "Europe/Moscow",
    )
    SE_1 = (
        "10Y1001A1001A44P",
        "SE1 BZ / MBA",
        "Europe/Stockholm",
    )
    SE_2 = (
        "10Y1001A1001A45N",
        "SE2 BZ / MBA",
        "Europe/Stockholm",
    )
    SE_3 = (
        "10Y1001A1001A46L",
        "SE3 BZ / MBA",
        "Europe/Stockholm",
    )
    SE_4 = (
        "10Y1001A1001A47J",
        "SE4 BZ / MBA",
        "Europe/Stockholm",
    )
    RS = (
        "10YCS-SERBIATSOV",
        "Serbia, EMS BZ / CA / MBA",
        "Europe/Belgrade",
    )
    SK = (
        "10YSK-SEPS-----K",
        "Slovakia, SEPS BZ / CA / MBA",
        "Europe/Bratislava",
    )
    SI = (
        "10YSI-ELES-----O",
        "Slovenia, ELES BZ / CA / MBA",
        "Europe/Ljubljana",
    )
    GB_NIR = (
        "10Y1001A1001A016",
        "Northern Ireland, SONI CA",
        "Europe/Belfast",
    )
    ES = (
        "10YES-REE------0",
        "Spain, REE BZ / CA / MBA",
        "Europe/Madrid",
    )
    SE = (
        "10YSE-1--------K",
        "Sweden, Sweden MBA, SvK CA",
        "Europe/Stockholm",
    )
    CH = (
        "10YCH-SWISSGRIDZ",
        "Switzerland, Swissgrid BZ / CA / MBA",
        "Europe/Zurich",
    )
    DE_TENNET = (
        "10YDE-EON------1",
        "TenneT GER CA",
        "Europe/Berlin",
    )
    DE_TRANSNET = (
        "10YDE-ENBW-----N",
        "TransnetBW CA",
        "Europe/Berlin",
    )
    TR = (
        "10YTR-TEIAS----W",
        "Turkey BZ / CA / MBA",
        "Europe/Istanbul",
    )
    UA = (
        "10Y1001C--00003F",
        "Ukraine, Ukraine BZ, MBA",
        "Europe/Kiev",
    )
    UA_DOBTPP = (
        "10Y1001A1001A869",
        "Ukraine-DobTPP CTA",
        "Europe/Kiev",
    )
    UA_BEI = (
        "10YUA-WEPS-----0",
        "Ukraine BEI CTA",
        "Europe/Kiev",
    )
    UA_IPS = (
        "10Y1001C--000182",
        "Ukraine IPS CTA",
        "Europe/Kiev",
    )
    XK = (
        "10Y1001C--00100H",
        "Kosovo/ XK CA / XK BZN",
        "Europe/Rome",
    )
    DE_AMP_LU = "10Y1001C--00002H", "Amprion LU CA", "Europe/Berlin"
