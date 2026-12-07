"""Thin async client for the TMB (api.tmb.cat/v1) public API.

TMB exposes several independent services under one base URL, all
authenticated the same way (an `app_id`/`app_key` query-string pair issued
by https://developer.tmb.cat/):

- `transit/linies/{bus,metro}` (+ `/parades` or `/estacions`): the static
  network catalog (lines, stops/stations, colors) as GeoJSON. Used only to
  populate the config/options flow dropdowns.
- `ibus/stops/{stop}`: real-time bus arrivals for a stop. Called *without* a
  line filter (TMB's own line-filtered variant is unreliable and frequently
  returns empty results regardless of the line passed), returning every line
  serving that stop; callers filter client-side.
- `itransit/metro/estacions`: real-time metro arrivals. The response is not
  scoped to a single line — it returns every line serving the requested
  station — so one call per station code covers every line there, same as
  iBus. L9/L10 are the exception to *which* code that call must use: see
  `_METRO_GROUP_STATION_LINES`.
- `planner/plan`: point-to-point multimodal trip planning.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, TypedDict

import aiohttp

from .const import API_BASE_URL


class TmbApiError(Exception):
    """Generic error talking to the TMB API."""


class TmbAuthError(TmbApiError):
    """The provided app_id/app_key was rejected."""


class LineInfo(TypedDict):
    code: str
    name: str
    color: str | None
    origin: str | None
    destination: str | None


class StopInfo(TypedDict):
    code: str
    name: str
    lat: float | None
    lon: float | None


class Arrival(TypedDict):
    line_code: str
    line_name: str
    station_code: str
    destination: str
    eta_sec: int


# L9 and L10 are published as separate branches (L9N/L9S/L10N/L10S), each
# with its own CODI_ESTACIO. iTransit does not key those branches by that
# catalog code. It keys them by ID_GRUP_ESTACIO, the physical station,
# which only differs at interchanges: La Sagrera L9N is catalog station
# 930 but the same group id 133 that L1 already uses. Asking iTransit for
# 930 returns no trains, so the sensor stays unknown while L1 at the same
# station (queried as 133) works. Everywhere else on those branches the
# two ids are equal, so resolving the group id is a no-op.
_METRO_GROUP_STATION_LINES = frozenset({"L9N", "L9S", "L10N", "L10S"})


class Itinerary(TypedDict):
    duration_seconds: int
    walk_distance_meters: int
    transfers: int
    overview: str
    description: str


def _as_str(props: dict[str, Any], keys: list[str]) -> str | None:
    for key in keys:
        value = props.get(key)
        if value is not None:
            return str(value)
    return None


class TmbApiClient:
    """Async client for the TMB public API."""

    def __init__(self, session: aiohttp.ClientSession, app_id: str, app_key: str) -> None:
        self._session = session
        self._app_id = app_id
        self._app_key = app_key
        # line_code -> {alias -> (iTransit station code, every alias for that stop)}
        self._metro_group_index: dict[str, dict[str, tuple[str, frozenset[str]]]] = {}
        # None until a branch-line request decides it. False sticks: the
        # /estacions/{id} path is not supported and the query-string form is
        # used from then on.
        self._branch_path_supported: bool | None = None

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        request_params = {"app_id": self._app_id, "app_key": self._app_key, **(params or {})}
        try:
            async with self._session.get(url, params=request_params) as resp:
                if resp.status in (401, 403):
                    raise TmbAuthError("Invalid TMB app_id/app_key")
                if resp.status != 200:
                    body = await resp.text()
                    raise TmbApiError(f"TMB API returned HTTP {resp.status}: {body[:200]}")
                try:
                    return await resp.json()
                except (aiohttp.ContentTypeError, ValueError) as err:
                    raise TmbApiError(
                        f"TMB API returned an unparsable response: {err}"
                    ) from err
        except aiohttp.ClientError as err:
            raise TmbApiError(f"Error communicating with TMB API: {err}") from err

    # ------------------------------------------------------------------
    # Static catalog (transit/linies/*) — used by the config/options flow.
    # ------------------------------------------------------------------

    async def async_get_bus_lines(self) -> list[LineInfo]:
        payload = await self._get(f"{API_BASE_URL}/transit/linies/bus")
        lines = []
        for feature in payload.get("features", []):
            props = feature.get("properties", {})
            code = _as_str(props, ["CODI_LINIA", "codi_linia"])
            name = _as_str(props, ["NOM_LINIA", "nom_linia"])
            if not code or not name:
                continue
            lines.append(
                LineInfo(
                    code=code,
                    name=name,
                    color=_as_str(props, ["COLOR_LINIA", "color_linia"]),
                    origin=_as_str(props, ["ORIGEN_LINIA", "origen_linia"]),
                    destination=_as_str(props, ["DESTI_LINIA", "desti_linia"]),
                )
            )
        lines.sort(key=lambda line: line["name"])
        return lines

    async def async_get_bus_line_stops(self, line_code: str) -> list[StopInfo]:
        payload = await self._get(
            f"{API_BASE_URL}/transit/linies/bus/{line_code}/parades"
        )
        return self._parse_stops(payload, code_keys=["CODI_PARADA", "codi_parada"])

    async def async_get_metro_lines(self) -> list[LineInfo]:
        payload = await self._get(f"{API_BASE_URL}/transit/linies/metro")
        lines = []
        for feature in payload.get("features", []):
            props = feature.get("properties", {})
            code = _as_str(props, ["CODI_LINIA", "codi_linia"])
            name = _as_str(props, ["NOM_LINIA", "nom_linia"])
            if not code:
                continue
            lines.append(
                LineInfo(
                    code=code,
                    name=name or f"L{code}",
                    color=_as_str(props, ["COLOR_LINIA", "color_linia"]),
                    origin=_as_str(props, ["ORIGEN_LINIA", "origen_linia"]),
                    destination=_as_str(props, ["DESTI_LINIA", "desti_linia"]),
                )
            )
        lines.sort(key=lambda line: line["name"])
        return lines

    async def async_get_metro_line_stations(self, line_code: str) -> list[StopInfo]:
        payload = await self._get(
            f"{API_BASE_URL}/transit/linies/metro/{line_code}/estacions"
        )
        return self._parse_stops(
            payload, code_keys=["CODI_ESTACIO", "codi_estacio", "CODI_GRUP_ESTACIO"]
        )

    @staticmethod
    def _parse_stops(payload: dict[str, Any], code_keys: list[str]) -> list[StopInfo]:
        stops: list[StopInfo] = []
        seen: set[str] = set()
        for feature in payload.get("features", []):
            props = feature.get("properties", {})
            code = _as_str(props, code_keys)
            if not code or code in seen:
                continue
            seen.add(code)
            geometry = feature.get("geometry") or {}
            coords = geometry.get("coordinates") if geometry.get("type") == "Point" else None
            lon, lat = (coords[0], coords[1]) if coords and len(coords) == 2 else (None, None)
            stops.append(
                StopInfo(
                    code=code,
                    name=_as_str(props, ["NOM_PARADA", "nom_parada", "NOM_ESTACIO", "nom_estacio"])
                    or f"#{code}",
                    lat=lat,
                    lon=lon,
                )
            )
        stops.sort(key=lambda stop: stop["name"])
        return stops

    # ------------------------------------------------------------------
    # Real-time arrivals.
    # ------------------------------------------------------------------

    async def async_get_bus_arrivals(self, stop_code: str) -> list[Arrival]:
        payload = await self._get(f"{API_BASE_URL}/ibus/stops/{stop_code}")
        entries = (payload.get("data") or {}).get("ibus") or []
        arrivals: list[Arrival] = []
        for entry in entries:
            line = entry.get("line")
            eta_min = entry.get("t-in-min")
            eta_sec = entry.get("t-in-s")
            if line is None or (eta_min is None and eta_sec is None):
                continue
            destination = (
                entry.get("destination")
                or entry.get("text-en")
                or entry.get("text-ca")
                or "?"
            )
            arrivals.append(
                Arrival(
                    line_code=str(line),
                    line_name="",
                    station_code="",
                    destination=str(destination),
                    eta_sec=int(eta_sec) if eta_sec is not None else int(eta_min) * 60,
                )
            )
        arrivals.sort(key=lambda arrival: arrival["eta_sec"])
        return arrivals

    async def async_metro_stop_query(
        self, line_name: str, line_code: str, stop_code: str
    ) -> tuple[str, frozenset[str], str | None]:
        """Return `(request_station, accepted_station_codes, line_scope)`.

        `line_scope` is set only for L9/L10. Those branches are requested
        with their line code, because an unfiltered station call answers
        for the classic line that owns that id (133 is L1 at La Sagrera)
        and leaves the branch out. For every other line `line_scope` is
        None and the catalog stop code is used unchanged.
        """
        stop_code = str(stop_code)
        if line_name.strip().upper() not in _METRO_GROUP_STATION_LINES:
            return stop_code, frozenset({stop_code}), None

        index = self._metro_group_index.get(line_code)
        if index is None:
            index = await self._async_load_metro_group_index(line_code)
        resolved = index.get(stop_code)
        if resolved is None:
            return stop_code, frozenset({stop_code}), line_code
        query, aliases = resolved
        return query, aliases, line_code

    async def _async_load_metro_group_index(
        self, line_code: str
    ) -> dict[str, tuple[str, frozenset[str]]]:
        payload = await self._get(f"{API_BASE_URL}/transit/linies/metro/{line_code}/estacions")
        index: dict[str, tuple[str, frozenset[str]]] = {}
        for feature in payload.get("features", []):
            props = feature.get("properties", {})
            catalog = _as_str(props, ["CODI_ESTACIO", "codi_estacio"])
            group = _as_str(props, ["ID_GRUP_ESTACIO", "id_grup_estacio"])
            per_line = _as_str(props, ["CODI_ESTACIO_LINIA", "codi_estacio_linia"])
            query = group or per_line or catalog
            if not query:
                continue
            aliases = frozenset(code for code in (catalog, group, per_line) if code)
            entry = (query, aliases)
            for code in aliases:
                index[code] = entry
        self._metro_group_index[line_code] = index
        return index

    async def _async_metro_payload(self, station_code: str, line_code: str | None) -> Any:
        """Load the iTransit payload for one station.

        Classic lines use `?estacions=`. L9/L10 use the station path plus
        `codi_linia`, which is the form that actually returns those branches.
        A 400/404 on that path is remembered and the query-string form is
        used afterwards; other errors still propagate.

        L9/L10 also need `temps_teoric=true`. iTransit lists the station and
        the branch, but leaves `propers_trens` empty unless scheduled times
        are requested. L1–L5 publish live predictions and do not need it.
        """
        if not line_code:
            return await self._get(
                f"{API_BASE_URL}/itransit/metro/estacions",
                {"estacions": station_code},
            )
        params = {"codi_linia": line_code, "temps_teoric": "true"}
        if self._branch_path_supported is False:
            return await self._get(
                f"{API_BASE_URL}/itransit/metro/estacions",
                {"estacions": station_code, **params},
            )
        try:
            payload = await self._get(
                f"{API_BASE_URL}/itransit/metro/estacions/{station_code}",
                params,
            )
        except TmbApiError as err:
            message = str(err)
            if "HTTP 404" not in message and "HTTP 400" not in message:
                raise
            self._branch_path_supported = False
            return await self._get(
                f"{API_BASE_URL}/itransit/metro/estacions",
                {"estacions": station_code, **params},
            )
        self._branch_path_supported = True
        return payload

    async def async_get_metro_arrivals(
        self, station_code: str, line_code: str | None = None
    ) -> list[Arrival]:
        """Fetch real-time metro arrivals for a station.

        `temps_arribada` is an absolute epoch-millisecond timestamp (matching
        the response's own `timestamp` field), not a relative countdown, so
        it has to be converted to "seconds from now" against the current
        wall-clock time.

        Station filtering is left to the caller. One response carries every
        line serving the station, and on L9/L10 the echoed `codi_estacio`
        is not always the code that was requested.
        """
        payload = await self._async_metro_payload(station_code, line_code)
        now_ms = time.time() * 1000
        arrivals: list[Arrival] = []
        for line in payload.get("linies") or []:
            parent_code = line.get("codi_linia")
            if parent_code is None:
                continue
            parent_name = str(line.get("nom_linia") or "")
            for station in line.get("estacions") or []:
                echoed_station = station.get("codi_estacio")
                if echoed_station is None:
                    continue
                for path in station.get("linies_trajectes") or []:
                    destination = path.get("desti_trajecte") or "?"
                    # The trajecte carries the branch identity (L9N vs L10N
                    # share a station). Fall back to the parent line when a
                    # trajecte omits it, which is what L1–L5 responses do.
                    path_code = path.get("codi_linia")
                    path_name = path.get("nom_linia")
                    for train in path.get("propers_trens") or []:
                        arrival_ms = train.get("temps_arribada")
                        if not isinstance(arrival_ms, (int, float)):
                            continue
                        arrivals.append(
                            Arrival(
                                line_code=str(path_code if path_code is not None else parent_code),
                                line_name=str(path_name if path_name else parent_name),
                                station_code=str(echoed_station),
                                destination=str(destination),
                                eta_sec=max(0, int((arrival_ms - now_ms) / 1000)),
                            )
                        )
        arrivals.sort(key=lambda arrival: arrival["eta_sec"])
        return arrivals

    # ------------------------------------------------------------------
    # Trip planner.
    # ------------------------------------------------------------------

    async def async_get_itineraries(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float
    ) -> list[Itinerary]:
        now = datetime.now()
        payload = await self._get(
            f"{API_BASE_URL}/planner/plan",
            {
                "fromPlace": f"{from_lat},{from_lon}",
                "toPlace": f"{to_lat},{to_lon}",
                "date": now.strftime("%m-%d-%Y"),
                "time": now.strftime("%I:%M%p"),
                "arriveBy": "false",
                "mode": "TRANSIT,WALK",
            },
        )
        plan = payload.get("plan") or {}
        itineraries: list[Itinerary] = []
        for it in plan.get("itineraries", []):
            legs = [leg for leg in it.get("legs", []) if leg.get("mode") != "WALK"]
            overview = ", ".join(leg.get("route", "?") for leg in legs)
            description = ", ".join(
                f"{leg.get('route', '?')} ({leg.get('from', {}).get('name')} -> "
                f"{leg.get('to', {}).get('name')})"
                for leg in legs
            )
            itineraries.append(
                Itinerary(
                    duration_seconds=int(it.get("duration", 0)),
                    walk_distance_meters=round(it.get("walkDistance", 0)),
                    transfers=int(it.get("transfers", 0)),
                    overview=overview,
                    description=description,
                )
            )
        return itineraries
