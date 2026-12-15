"""hbix_client.py — stdlib-only Python client for the hbix building-energy REST APIs.

This lets GitHub Copilot (or any Python code) call the hbix services directly
over HTTP without going through MCP. No third-party dependencies — only
``urllib.request``/``urllib.parse``/``json`` from the standard library.

Auth
----
Every ``/api/*`` request sends an ``X-API-Key`` header. Set it via the
``HBIX_API_KEY`` environment variable, or pass ``api_key=`` explicitly to
``HbixClient()``. Calling a method without a key raises ``HbixAuthError``
with a clear message.

Navigation
----------
The client is a small NAVIGABLE TREE, not 100 flat functions. Each hbix
service is exposed as a namespace attribute (``client.codes``,
``client.geocoding``, ``client.weather``, ``client.building_stock``,
``client.modelling``, ``client.simulation``), and each namespace has one
method per REST endpoint of that service. Use ``client.discover()`` to list
available services, and ``client.<service>.discover()`` to list a single
service's methods (or fetch its ``llms.txt`` if the deployment serves one).

Usage
-----
    from hbix_client import HbixClient
    client = HbixClient()   # base_url from HBIX_API_URL, api_key from HBIX_API_KEY
    client.codes.search("necb", "fenestration")
    client.weather.query_stations_by_metric("hdd_18c", limit=3)
"""

from __future__ import annotations

import inspect
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

# Services run as Lambdas behind API Gateway, whose integration timeout is 29s.
# A request that exceeds it comes back as a gateway 5xx — so the client timeout
# must sit ABOVE 29s, or urllib raises its own socket timeout first and the
# caller sees a connection error instead of the status the server actually sent.
DEFAULT_TIMEOUT = 35.0

# Transient by nature: a Lambda cold start that blew the 29s ceiling, a gateway
# hiccup, a dropped connection. Retrying these is usually enough. 4xx is never
# retried — the request itself is the problem and repeating it won't help.
RETRY_STATUSES = frozenset({500, 502, 503, 504})

DEFAULT_MAX_RETRIES = 2  # i.e. up to 3 attempts
DEFAULT_BACKOFF = 0.5  # seconds; doubles each attempt (0.5s, then 1.0s)

__all__ = ["HbixClient", "HbixApiError", "HbixAuthError"]

DEFAULT_BASE_URL = "https://3ucoopudrb.execute-api.ca-central-1.amazonaws.com/prod"

# Fallback service directory used by HbixClient.discover() when llms.txt
# isn't reachable (e.g. not deployed yet, offline dev, network blocked).
_FALLBACK_SERVICES = [
    {"service": "codes", "purpose": "Building codes (NECB, NBC, ASHRAE 62.1): sections, tables, figures, search, edition diffs, jobs."},
    {"service": "geocoding", "purpose": "Canadian geocoding, climate zones, FSA postal areas, census profiles, province/CSD boundaries."},
    {"service": "weather", "purpose": "Canadian weather stations, EPW/STAT/DDY files, hourly data, design conditions, degree days."},
    {"service": "building_stock", "purpose": "Canadian building footprints (NRCan), stats by province/FSA/climate zone, NREL ComStock/ResStock."},
    {"service": "modelling", "purpose": "EnergyPlus/OpenStudio IDD schema lookup, output variables, EMS actuators, HPXML schema."},
    {"service": "simulation", "purpose": "EnergyPlus/OpenStudio/HPXML simulation submission, status, results, bulk jobs, format conversion."},
]


class HbixAuthError(Exception):
    """Raised when an API call requires an API key and none was configured."""


class HbixApiError(Exception):
    """Raised when the hbix API returns a non-2xx response.

    Attributes:
        status: HTTP status code (0 if the request never reached the server).
        body: Raw response body (str), included for debugging.
        url: The request URL that failed.
    """

    def __init__(self, status: int, body: str, url: str = ""):
        self.status = status
        self.body = body
        self.url = url
        suffix = f" ({url})" if url else ""
        super().__init__(f"HBIX API error {status}{suffix}: {body}")


# =============================================================================
# Transport
# =============================================================================


class _Transport:
    """Low-level HTTP transport: builds URLs, adds auth, encodes JSON, parses responses."""

    def __init__(
        self,
        base_url: str,
        api_key: Optional[str],
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff: float = DEFAULT_BACKOFF,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.max_retries = max_retries
        self.backoff = backoff

    def _require_key(self) -> str:
        if not self.api_key:
            raise HbixAuthError(
                "No API key configured. Pass api_key=... to HbixClient(), or set "
                "the HBIX_API_KEY environment variable."
            )
        return self.api_key

    def _build_url(self, path: str, params: Optional[dict] = None) -> str:
        url = f"{self.base_url}{path}"
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                query = urllib.parse.urlencode(filtered, doseq=True)
                url = f"{url}?{query}"
        return url

    def _headers(self, require_auth: bool, content_type: Optional[str] = None) -> dict:
        headers = {"Accept": "application/json"}
        if require_auth:
            headers["X-API-Key"] = self._require_key()
        elif self.api_key:
            headers["X-API-Key"] = self.api_key
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _request(
        self,
        method: str,
        url: str,
        headers: dict,
        data: Optional[bytes],
        timeout: float,
        retry: bool = False,
    ) -> bytes:
        """Perform one HTTP request, optionally retrying transient failures.

        ``retry`` is opt-in per call rather than global because retrying is only
        safe for requests that can be repeated without side effects. GETs qualify;
        most POSTs do NOT — re-sending ``POST /api/simulations`` would submit a
        second job, which is the documented "duplicate jobs after a retry" trap.
        Callers that know their POST is read-only (a search, a calculation) pass
        ``retry=True`` explicitly.

        Retries cover gateway 5xx (see RETRY_STATUSES) and connection-level
        failures, which on this platform usually mean a Lambda cold start that ran
        past the 29s ceiling. That failure is self-healing — the work it was doing
        (warming a vector index, say) completes and the next attempt succeeds — so
        a couple of tries with a short backoff is normally enough.
        """
        attempts = self.max_retries + 1 if retry else 1
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                if last or e.code not in RETRY_STATUSES:
                    body = e.read().decode("utf-8", errors="replace")
                    raise HbixApiError(e.code, body, url) from None
            except urllib.error.URLError as e:
                # Covers socket timeouts and dropped connections. Note this is
                # also raised when a request WAS delivered but the response never
                # arrived — which is exactly why non-idempotent calls don't retry.
                if last:
                    raise HbixApiError(0, str(e.reason), url) from None
            time.sleep(self.backoff * (2**attempt))
        raise AssertionError("unreachable")  # pragma: no cover

    def get(self, path: str, params: Optional[dict] = None, require_auth: bool = True,
            timeout: float = DEFAULT_TIMEOUT, retry: bool = True) -> Any:
        """GET a path. Retries transient failures by default — GETs are idempotent."""
        url = self._build_url(path, params)
        raw = self._request("GET", url, self._headers(require_auth), None, timeout, retry=retry)
        return json.loads(raw) if raw else None

    def post(self, path: str, json_body: Optional[dict] = None, params: Optional[dict] = None,
              require_auth: bool = True, timeout: float = DEFAULT_TIMEOUT, retry: bool = False) -> Any:
        """POST a path. Does NOT retry by default.

        Many POSTs here create things — a simulation job, a chat job, a queued
        conversion — and re-sending one submits it twice. Pass ``retry=True`` only
        for POSTs that are read-only (search, calculation).
        """
        url = self._build_url(path, params)
        data = None
        content_type = None
        if json_body is not None:
            # Drop None-valued keys so optional params fall back to the server's
            # defaults (sending explicit null trips FastAPI validation).
            body = {k: v for k, v in json_body.items() if v is not None}
            data = json.dumps(body).encode("utf-8")
            content_type = "application/json"
        raw = self._request("POST", url, self._headers(require_auth, content_type), data,
                            timeout, retry=retry)
        return json.loads(raw) if raw else None

    def delete(self, path: str, params: Optional[dict] = None, require_auth: bool = True,
               timeout: float = DEFAULT_TIMEOUT, retry: bool = False) -> Any:
        """DELETE a path. Does NOT retry by default — deletes are not always idempotent here."""
        url = self._build_url(path, params)
        raw = self._request("DELETE", url, self._headers(require_auth), None, timeout, retry=retry)
        return json.loads(raw) if raw else None

    def get_bytes(self, path: str, params: Optional[dict] = None, require_auth: bool = True,
                  timeout: float = DEFAULT_TIMEOUT, retry: bool = True) -> bytes:
        """GET a binary payload (e.g. figure images) instead of parsing JSON."""
        url = self._build_url(path, params)
        return self._request("GET", url, self._headers(require_auth), None, timeout, retry=retry)

    def get_text(self, path: str, require_auth: bool = False, timeout: float = 10.0) -> str:
        """GET a plain-text payload (e.g. llms.txt). Not JSON-parsed."""
        url = self._build_url(path)
        raw = self._request("GET", url, self._headers(require_auth), None, timeout)
        return raw.decode("utf-8", errors="replace")


# =============================================================================
# Namespace base class
# =============================================================================


class _Namespace:
    """Base class for a per-service namespace. Holds a transport back-reference."""

    _service_path = ""  # URL segment used for llms.txt discovery, e.g. "codes"
    _service_name = ""  # human-readable name for fallback discovery

    def __init__(self, transport: _Transport):
        self._t = transport

    def _get(self, path: str, params: Optional[dict] = None) -> Any:
        return self._t.get(f"/{self._service_path}{path}", params)

    def _post(self, path: str, json_body: Optional[dict] = None, params: Optional[dict] = None,
              retry: bool = False) -> Any:
        """POST under this namespace. ``retry=True`` only for read-only POSTs."""
        return self._t.post(f"/{self._service_path}{path}", json_body, params, retry=retry)

    def _delete(self, path: str, params: Optional[dict] = None) -> Any:
        return self._t.delete(f"/{self._service_path}{path}", params)

    def discover(self) -> dict:
        """Discover this service's capabilities.

        Tries ``<base_url>/<service>/llms.txt`` first (if the deployment
        serves one); falls back to introspecting this namespace's own
        methods (name + one-line docstring summary) so it works even before
        llms.txt exists.
        """
        try:
            text = self._t.get_text(f"/{self._service_path}/llms.txt")
            return {"service": self._service_name, "source": "llms.txt", "content": text}
        except Exception:
            methods = []
            for name, fn in inspect.getmembers(self, predicate=inspect.ismethod):
                if name.startswith("_") or name == "discover":
                    continue
                doc = (fn.__doc__ or "").strip().split("\n")[0]
                methods.append({"method": name, "summary": doc})
            methods.sort(key=lambda m: m["method"])
            return {"service": self._service_name, "source": "introspection", "methods": methods}


# =============================================================================
# codes namespace
# =============================================================================


class CodesNamespace(_Namespace):
    """Building codes: NECB, NBC, ASHRAE 62.1 — sections, tables, figures, search, edition diffs, jobs."""

    _service_path = "codes"
    _service_name = "codes"

    def list_codes(self) -> Any:
        """List all available building codes (e.g. necb, nbc, ashrae621) with their editions."""
        return self._get("/api/codes")

    def get_code_info(self, code: str) -> Any:
        """Get detailed info about a code: editions, divisions, section/table counts.

        Args:
            code: Code id, e.g. "necb", "ashrae621".
        """
        return self._get(f"/api/codes/{code}")

    def query_sections(self, code: str, edition: Optional[str] = None, section_pattern: Optional[str] = None,
                        hierarchy_level: Optional[str] = None, keyword: Optional[str] = None, limit: int = 20) -> Any:
        """Search sections/articles in a building code.

        Args:
            code: Code id, e.g. "necb".
            edition: Code edition, e.g. "2020".
            section_pattern: SQL LIKE pattern, e.g. "3.2.%".
            hierarchy_level: Filter by hierarchy level, e.g. "article".
            keyword: Keyword search within section text.
            limit: Max results (1-100).
        """
        return self._get(f"/api/{code}/sections", {
            "edition": edition, "section_pattern": section_pattern,
            "hierarchy_level": hierarchy_level, "keyword": keyword, "limit": limit,
        })

    def get_section(self, code: str, section_number: str, edition: Optional[str] = None,
                     include_sentences: bool = True, division: Optional[str] = None) -> Any:
        """Get a specific section/article by number, with full text and sentence breakdown.

        Args:
            code: Code id, e.g. "necb".
            section_number: Section number, e.g. "3.2.1.2.".
            edition: Code edition, e.g. "2020".
            include_sentences: Include sentence-level breakdown.
            division: Division (A/B/C); required if the section exists in multiple divisions.
        """
        return self._get(f"/api/{code}/sections/{section_number}", {
            "edition": edition, "include_sentences": include_sentences, "division": division,
        })

    def list_tables(self, code: str, edition: Optional[str] = None, hierarchy_level: Optional[str] = None) -> Any:
        """List all tables for a building code edition.

        Args:
            code: Code id, e.g. "necb".
            edition: Code edition, e.g. "2020".
            hierarchy_level: Filter by hierarchy level.
        """
        return self._get(f"/api/{code}/tables", {"edition": edition, "hierarchy_level": hierarchy_level})

    def get_table(self, code: str, table_number: str, edition: Optional[str] = None,
                   division: Optional[str] = None, inline: bool = False) -> Any:
        """Get a specific table with all rows. Large tables (>50 rows) return a handle unless inline=True.

        Args:
            code: Code id, e.g. "necb".
            table_number: Table number, e.g. "3.2.2.2.".
            edition: Code edition, e.g. "2020".
            division: Division (A/B/C); required if the table exists in multiple divisions.
            inline: Force inline data instead of a handle reference.
        """
        return self._get(f"/api/{code}/tables/{table_number}", {
            "edition": edition, "division": division, "inline": inline,
        })

    def list_figures(self, code: str, edition: Optional[str] = None, hierarchy_level: Optional[str] = None) -> Any:
        """List all figures for a building code edition.

        Args:
            code: Code id, e.g. "necb".
            edition: Code edition, e.g. "2020".
            hierarchy_level: Filter by hierarchy level.
        """
        return self._get(f"/api/{code}/figures", {"edition": edition, "hierarchy_level": hierarchy_level})

    def get_figure_info(self, code: str, figure_label: str, edition: Optional[str] = None,
                         division: Optional[str] = None) -> Any:
        """Get figure metadata: caption, AI description, dimensions.

        Args:
            code: Code id, e.g. "necb".
            figure_label: Figure label, e.g. "A-3.2.1.1.(1)".
            edition: Code edition, e.g. "2020".
            division: Division (A/B/C); required if the figure exists in multiple divisions.
        """
        return self._get(f"/api/{code}/figures/{figure_label}/info", {"edition": edition, "division": division})

    def get_figure_image(self, code: str, figure_label: str, edition: Optional[str] = None,
                          division: Optional[str] = None) -> bytes:
        """Download a figure image as WebP bytes.

        Args:
            code: Code id, e.g. "necb".
            figure_label: Figure label, e.g. "A-3.2.1.1.(1)".
            edition: Code edition, e.g. "2020".
            division: Division (A/B/C); required if the figure exists in multiple divisions.

        Returns:
            Raw WebP image bytes.
        """
        return self._t.get_bytes(f"/{self._service_path}/api/{code}/figures/{figure_label}/image", {"edition": edition, "division": division})

    def search(self, code: str, q: str, edition: Optional[str] = None, content_types: Optional[str] = None,
               limit: int = 20) -> Any:
        """Keyword search across sections, tables, and figures.

        Args:
            code: Code id, e.g. "necb".
            q: Search query, e.g. "insulation".
            edition: Code edition, e.g. "2020".
            content_types: Comma-separated subset: "sections,tables,figures".
            limit: Max results per content type (1-50).
        """
        return self._get(f"/api/{code}/search", {"q": q, "edition": edition, "content_types": content_types, "limit": limit})

    def semantic_search(self, code: str, query: str, edition: Optional[str] = None, top_k: int = 5,
                         use_query_understanding: bool = True) -> Any:
        """Natural language semantic search using vector embeddings.

        Args:
            code: Code id, e.g. "necb".
            query: Natural language query, e.g. "wall insulation requirements for climate zone 6".
            edition: Code edition, e.g. "2020".
            top_k: Number of results (1-20).
            use_query_understanding: Enable entity extraction for better matching.
        """
        return self._post(f"/api/{code}/semantic-search", retry=True, json_body={
            "query": query, "edition": edition, "top_k": top_k, "use_query_understanding": use_query_understanding,
        })

    def list_index_terms(self, code: str, edition: Optional[str] = None, prefix: str = "", limit: int = 50) -> Any:
        """Browse the code's alphabetical index, optionally filtered by term prefix.

        Args:
            code: Code id, e.g. "necb".
            edition: Code edition, e.g. "2020".
            prefix: Term prefix filter, e.g. "insul".
            limit: Max results (1-200).
        """
        return self._get(f"/api/{code}/index", {"edition": edition, "prefix": prefix, "limit": limit})

    def lookup_index(self, code: str, term: str, edition: Optional[str] = None, include_children: bool = True) -> Any:
        """Fast topic lookup via the alphabetical index (~5ms, much faster than semantic search).

        Args:
            code: Code id, e.g. "necb".
            term: Index term, e.g. "insulation".
            edition: Code edition, e.g. "2020".
            include_children: Include sub-terms.
        """
        return self._get(f"/api/{code}/index/{term}", {"edition": edition, "include_children": include_children})

    def get_stats(self, code: str, edition: Optional[str] = None) -> Any:
        """Get content statistics (section/table/figure counts by division).

        Args:
            code: Code id, e.g. "necb".
            edition: Code edition, e.g. "2020".
        """
        return self._get(f"/api/{code}/stats", {"edition": edition})

    def list_mappings(self, code: str, from_edition: str, to_edition: str, content_type: str = "section",
                       mapping_type: Optional[str] = None, division: Optional[str] = None,
                       significance: Optional[str] = None, limit: int = 100) -> Any:
        """List what changed between two editions of a code (unchanged/renamed/new/removed).

        Args:
            code: Code id, e.g. "necb".
            from_edition: Source edition, e.g. "2020".
            to_edition: Target edition, e.g. "2025".
            content_type: "section", "table", or "figure".
            mapping_type: Filter: unchanged, renamed, new, removed.
            division: Filter by division (A/B/C).
            significance: Filter by diff significance: trivial, minor, moderate, significant, major.
            limit: Max results (1-500).
        """
        return self._get(f"/api/{code}/mappings", {
            "from_edition": from_edition, "to_edition": to_edition, "content_type": content_type,
            "mapping_type": mapping_type, "division": division, "significance": significance, "limit": limit,
        })

    def get_mapping(self, code: str, item_number: str, from_edition: str, to_edition: str,
                     content_type: str = "section", division: Optional[str] = None) -> Any:
        """Get the edition mapping for a specific item (renamed/removed/new + confidence).

        Args:
            code: Code id, e.g. "necb".
            item_number: Section/table/figure number, e.g. "3.2.1.2.".
            from_edition: Source edition, e.g. "2020".
            to_edition: Target edition, e.g. "2025".
            content_type: "section", "table", or "figure".
            division: Division (A/B/C); required if the item exists in multiple divisions.
        """
        return self._get(f"/api/{code}/mappings/{item_number}", {
            "from_edition": from_edition, "to_edition": to_edition, "content_type": content_type, "division": division,
        })

    def get_diff(self, code: str, item_number: str, from_edition: str, to_edition: str,
                  content_type: str = "section", division: Optional[str] = None) -> Any:
        """Get the detailed content diff for an item between editions (similarity, line changes, summary).

        Args:
            code: Code id, e.g. "necb".
            item_number: Section/table/figure number, e.g. "3.2.1.2.".
            from_edition: Source edition, e.g. "2020".
            to_edition: Target edition, e.g. "2025".
            content_type: "section", "table", or "figure".
            division: Division (A/B/C); required if the item exists in multiple divisions.
        """
        return self._get(f"/api/{code}/mappings/{item_number}/diff", {
            "from_edition": from_edition, "to_edition": to_edition, "content_type": content_type, "division": division,
        })

    def ashrae_outdoor_air_rate(self, occupancy_category: str, zone_area_m2: float, zone_population: float,
                                 effectiveness: Optional[float] = None) -> Any:
        """Calculate required outdoor air ventilation rate per ASHRAE 62.1 Table 6.2.2.1.

        Args:
            occupancy_category: Occupancy category from Table 6.2.2.1, e.g. "Office space".
            zone_area_m2: Zone floor area in square metres.
            zone_population: Number of occupants in the zone.
            effectiveness: Zone air distribution effectiveness (defaults per ASHRAE if omitted).
        """
        return self._post("/api/ashrae621/outdoor-air-rate", retry=True, json_body={
            "occupancy_category": occupancy_category, "zone_area_m2": zone_area_m2,
            "zone_population": zone_population, "effectiveness": effectiveness,
        })

    def ashrae_lookup_occupancy(self, space_type: str) -> Any:
        """Look up ASHRAE 62.1 Table 6.2.2.1 ventilation rates for an occupancy/space type.

        Args:
            space_type: Space type name, e.g. "Office space".
        """
        return self._get(f"/api/ashrae621/occupancy/{space_type}")

    def climate_zone_lookup(self, location: str, province: Optional[str] = None, code: str = "necb") -> Any:
        """Look up the Canadian climate zone for a city via a building-code edition's data.

        Args:
            location: City name, e.g. "Ottawa".
            province: Province code, e.g. "ON".
            code: Code id supplying the climate zone table, defaults to "necb".
        """
        return self._get(f"/api/{code}/climate-zone/{location}", {"province": province})

    def create_job(self, message: str, type: str = "agent_chat", stream: bool = False,
                    actor_id: Optional[str] = None, session_id: Optional[str] = None) -> Any:
        """Create an async job (e.g. an agent chat query) for long-running tasks.

        Args:
            message: The message/query for the job.
            type: Job type: "agent_chat" or "simulation".
            stream: If true, the server returns an SSE stream instead of a job_id (not decoded by this client).
            actor_id: Optional user/session identifier.
            session_id: Optional session ID for conversation persistence.
        """
        return self._post("/api/jobs", {
            "type": type, "message": message, "stream": stream, "actor_id": actor_id, "session_id": session_id,
        })

    def get_job(self, job_id: str, wait: Optional[int] = None) -> Any:
        """Get job status and result.

        Args:
            job_id: Job ID returned from create_job().
            wait: Optional long-poll timeout in seconds (1-120) to wait for completion.
        """
        return self._get(f"/api/jobs/{job_id}", {"wait": wait})

    def list_jobs(self, status: Optional[str] = None, limit: int = 20) -> Any:
        """List jobs for the current caller, optionally filtered by status.

        Args:
            status: Filter by status: pending, running, completed, failed, cancelled.
            limit: Max jobs to return (1-100).
        """
        return self._get("/api/jobs", {"status": status, "limit": limit})

    def cancel_job(self, job_id: str) -> Any:
        """Cancel a pending or running job.

        Args:
            job_id: Job ID to cancel.
        """
        return self._post(f"/api/jobs/{job_id}/cancel")


# =============================================================================
# geocoding namespace
# =============================================================================


class GeocodingNamespace(_Namespace):
    """Geocoding, climate zones, and FSA postal areas (Canada)."""

    _service_path = "geocoding"
    _service_name = "geocoding"

    def list_regions(self) -> Any:
        """List all available geocoding regions (e.g. "canada") with their supported features."""
        return self._get("/api/regions")

    def get_region_stats(self, region: str) -> Any:
        """Get location/province/climate-zone counts for a region.

        Args:
            region: Region id, e.g. "canada".
        """
        return self._get(f"/api/{region}/stats")

    def search_locations(self, region: str, q: str, province: Optional[str] = None, limit: int = 10) -> Any:
        """Fuzzy-search for locations by name, optionally filtered by province.

        Args:
            region: Region id, e.g. "canada".
            q: Search query, e.g. "Ottawa".
            province: Province/state code filter, e.g. "ON".
            limit: Max results (1-100).
        """
        return self._get(f"/api/{region}/locations", {"q": q, "province": province, "limit": limit})

    def get_location(self, region: str, name: str, province: Optional[str] = None) -> Any:
        """Get a specific location by exact name.

        Args:
            region: Region id, e.g. "canada".
            name: Location name, e.g. "Ottawa".
            province: Province/state code, e.g. "ON".
        """
        return self._get(f"/api/{region}/locations/{name}", {"province": province})

    def reverse_geocode(self, region: str, latitude: float, longitude: float, radius_km: float = 50.0) -> Any:
        """Find the nearest named location to a coordinate.

        Args:
            region: Region id, e.g. "canada".
            latitude: Latitude in decimal degrees.
            longitude: Longitude in decimal degrees.
            radius_km: Search radius in kilometres.
        """
        return self._post(f"/api/{region}/reverse-geocode", retry=True, json_body={
            "latitude": latitude, "longitude": longitude, "radius_km": radius_km,
        })

    def batch_geocode(self, locations: list[dict]) -> Any:
        """Batch geocode Canadian cities to lat/lon (multi-tier fuzzy matching, up to 2000 entries).

        Args:
            locations: List of dicts like {"name": "Toronto", "province": "ON"}.
        """
        return self._post("/api/canada/batch-geocode", {"locations": locations}, retry=True)

    def list_climate_zones(self, zone: Optional[str] = None, province: Optional[str] = None, limit: int = 100) -> Any:
        """List NECB climate zone entries (Table C-1), optionally filtered by zone/province.

        Args:
            zone: Filter by zone: 4, 5, 6, 7A, 7B, 8.
            province: Filter by province code.
            limit: Max results (1-1000).
        """
        return self._get("/api/canada/climate-zones", {"zone": zone, "province": province, "limit": limit})

    def get_climate_zone(self, location: str, province: Optional[str] = None) -> Any:
        """Get the NECB climate zone for a Canadian city (Table C-1 lookup).

        Args:
            location: City name, e.g. "Ottawa".
            province: Province code, e.g. "ON".
        """
        return self._get(f"/api/canada/climate-zones/{location}", {"province": province})

    def calculate_climate_zone_from_hdd(self, hdd: float) -> Any:
        """Calculate the NECB climate zone from a Heating Degree Days value.

        Args:
            hdd: Heating Degree Days (base 18C).
        """
        return self._post("/api/canada/climate-zones/calculate", {"hdd": hdd}, retry=True)

    def list_provinces(self, region: str) -> Any:
        """List all provinces/states in a region.

        Args:
            region: Region id, e.g. "canada".
        """
        return self._get(f"/api/{region}/provinces")

    def get_province_boundary(self, region: str, code: str) -> Any:
        """Get the GeoJSON boundary polygon for a province/state.

        Args:
            region: Region id, e.g. "canada".
            code: Province/state code, e.g. "ON".
        """
        return self._get(f"/api/{region}/provinces/{code}/boundary")

    def get_all_boundaries(self, region: str) -> Any:
        """Get all province/state boundaries as one GeoJSON FeatureCollection.

        Args:
            region: Region id, e.g. "canada".
        """
        return self._get(f"/api/{region}/boundaries")

    def geocode_address(self, region: str, q: str, city: Optional[str] = None, province: Optional[str] = None,
                         postal_code: Optional[str] = None, limit: int = 5) -> Any:
        """Geocode a street address to lat/lon coordinates.

        Args:
            region: Region id, e.g. "canada".
            q: Street address, e.g. "148 Roy Ave".
            city: City name, e.g. "Ottawa".
            province: Province code, e.g. "ON".
            postal_code: Postal code, e.g. "K1S 4B2".
            limit: Max results (1-20).
        """
        return self._get(f"/api/{region}/geocode", {
            "q": q, "city": city, "province": province, "postal_code": postal_code, "limit": limit,
        })

    def search_fsa_by_coords(self, region: str, lat: float, lon: float, radius_km: float = 50.0) -> Any:
        """Find the nearest FSA to coordinates by centroid distance. Deprecated: prefer point_to_fsa().

        Args:
            region: Region id, e.g. "canada".
            lat: Latitude in decimal degrees.
            lon: Longitude in decimal degrees.
            radius_km: Search radius in kilometres.
        """
        return self._get(f"/api/{region}/fsa", {"lat": lat, "lon": lon, "radius_km": radius_km})

    def point_to_fsa(self, region: str, latitude: float, longitude: float) -> Any:
        """Find which FSA contains a coordinate via point-in-polygon (falls back to nearest centroid).

        Args:
            region: Region id, e.g. "canada".
            latitude: Latitude in decimal degrees.
            longitude: Longitude in decimal degrees.
        """
        return self._post(f"/api/{region}/fsa/point-lookup", {"latitude": latitude, "longitude": longitude}, retry=True)

    def compare_fsa_demographics(self, region: str, fsa_codes: list[str], metrics: list[str]) -> Any:
        """Compare specific demographic metrics across multiple FSAs (max 10).

        Args:
            region: Region id, e.g. "canada".
            fsa_codes: FSA codes to compare, e.g. ["K1A", "M5V"].
            metrics: Metric names, e.g. ["total_population", "median_household_income"].
        """
        return self._post(f"/api/{region}/fsa/compare", {"fsa_codes": fsa_codes, "metrics": metrics}, retry=True)

    def search_fsa_by_criteria(self, region: str, criteria: dict, province_code: Optional[str] = None,
                                limit: int = 20) -> Any:
        """Search FSAs matching demographic criteria.

        Args:
            region: Region id, e.g. "canada".
            criteria: Filter criteria, e.g. {"population_min": 10000, "median_income_min": 80000}.
            province_code: Optional province filter.
            limit: Max results (1-100).
        """
        return self._post(f"/api/{region}/fsa/search", retry=True, json_body={
            "criteria": criteria, "province_code": province_code, "limit": limit,
        })

    def list_fsa_by_province(self, region: str, province_code: str, limit: int = 100) -> Any:
        """List Forward Sortation Areas in a province.

        Args:
            region: Region id, e.g. "canada".
            province_code: Province code, e.g. "ON".
            limit: Max results (1-1000).
        """
        return self._get(f"/api/{region}/fsa/by-province/{province_code}", {"limit": limit})

    def get_fsa(self, region: str, fsa_code: str) -> Any:
        """Get a Forward Sortation Area by code.

        Args:
            region: Region id, e.g. "canada".
            fsa_code: FSA code, e.g. "K1A".
        """
        return self._get(f"/api/{region}/fsa/{fsa_code}")

    def get_fsa_boundary(self, region: str, fsa_code: str) -> Any:
        """Get the GeoJSON boundary polygon for an FSA.

        Args:
            region: Region id, e.g. "canada".
            fsa_code: FSA code, e.g. "K1A".
        """
        return self._get(f"/api/{region}/fsa/{fsa_code}/boundary")

    def get_fsa_census_profile(self, region: str, fsa_code: str, include: Optional[list[str]] = None) -> Any:
        """Get census profile (population, demographics, income, housing) for an FSA.

        Args:
            region: Region id, e.g. "canada".
            fsa_code: FSA code, e.g. "K1A".
            include: Data categories to include: population, demographics, income, housing.
        """
        return self._get(f"/api/{region}/fsa/{fsa_code}/census", {"include": include})

    def fsa_to_climate_zone(self, region: str, fsa_code: str) -> Any:
        """Get the NECB climate zone for an FSA, based on its nearest Table C-1 city.

        Args:
            region: Region id, e.g. "canada".
            fsa_code: FSA code, e.g. "K1A".
        """
        return self._get(f"/api/{region}/fsa/{fsa_code}/climate-zone")

    def list_csd_by_province(self, region: str, province_code: str, limit: int = 100) -> Any:
        """List Census Subdivisions (municipalities) in a province.

        Args:
            region: Region id, e.g. "canada".
            province_code: Province code, e.g. "ON".
            limit: Max results (1-1000).
        """
        return self._get(f"/api/{region}/csd/by-province/{province_code}", {"limit": limit})

    def get_csd(self, region: str, csd_uid: str) -> Any:
        """Get a Census Subdivision by its StatsCan UID.

        Args:
            region: Region id, e.g. "canada".
            csd_uid: StatsCan CSD UID, e.g. "3506008" (Ottawa).
        """
        return self._get(f"/api/{region}/csd/{csd_uid}")

    def get_csd_boundary(self, region: str, csd_uid: str) -> Any:
        """Get the GeoJSON boundary polygon for a Census Subdivision.

        Args:
            region: Region id, e.g. "canada".
            csd_uid: StatsCan CSD UID, e.g. "3506008".
        """
        return self._get(f"/api/{region}/csd/{csd_uid}/boundary")


# =============================================================================
# weather namespace
# =============================================================================


class WeatherNamespace(_Namespace):
    """Canadian weather data: stations, EPW/STAT/DDY files, hourly data, design conditions."""

    _service_path = "weather"
    _service_name = "weather"

    def list_stations(self, province: Optional[str] = None, limit: int = 50, offset: int = 0) -> Any:
        """List weather stations, optionally filtered by province.

        Args:
            province: Province code filter, e.g. "ON".
            limit: Max results (1-500).
            offset: Pagination offset.
        """
        return self._get("/api/stations", {"province": province, "limit": limit, "offset": offset})

    def search_stations(self, q: str, limit: int = 20) -> Any:
        """Search weather stations by name or station ID.

        Args:
            q: Search query, e.g. "Ottawa" or "716280".
            limit: Max results (1-100).
        """
        return self._get("/api/stations/search", {"q": q, "limit": limit})

    def search_files(self, q: str, format: Optional[str] = None, category: Optional[str] = None,
                      limit: int = 50) -> Any:
        """Search weather files by filename, station name, or station ID.

        Args:
            q: Search query, e.g. "Toronto" or "716280".
            format: Filter by format, e.g. "CWEC2020".
            category: Filter by category, e.g. "historical".
            limit: Max results (1-100).
        """
        return self._get("/api/files/search", {"q": q, "format": format, "category": category, "limit": limit})

    def find_nearest(self, lat: float, lon: float, limit: int = 5) -> Any:
        """Find the nearest weather stations to a location, sorted by distance.

        Args:
            lat: Latitude.
            lon: Longitude.
            limit: Max results (1-20).
        """
        return self._get("/api/stations/nearest", {"lat": lat, "lon": lon, "limit": limit})

    def get_station(self, station_id: str) -> Any:
        """Get station metadata and available weather-file formats.

        Args:
            station_id: Station ID, e.g. "716280".
        """
        return self._get(f"/api/stations/{station_id}")

    def list_formats(self, station_id: str, category: Optional[str] = None) -> Any:
        """List available weather file formats (historical/future) for a station.

        Args:
            station_id: Station ID, e.g. "716280".
            category: "historical" or "future".
        """
        return self._get(f"/api/stations/{station_id}/formats", {"category": category})

    def get_file_metadata(self, station_id: str, format: str) -> Any:
        """Get raw S3 key metadata (EPW/STAT/DDY) for a station/format, without presigning.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
        """
        return self._get(f"/api/stations/{station_id}/files/{format}")

    def get_weather_file_url(self, station_id: str, format: str, file_type: str, redirect: bool = False,
                              expiration_hours: int = 1) -> Any:
        """Get a presigned download URL for a weather file (EPW, STAT, or DDY).

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
            file_type: One of "epw", "stat", "ddy".
            redirect: If true, server returns an HTTP redirect instead of JSON (not followed by this client's JSON parser; pass False for programmatic use).
            expiration_hours: URL expiration in hours (1-24).
        """
        return self._get(f"/api/stations/{station_id}/files/{format}/{file_type}", {
            "redirect": redirect, "expiration_hours": expiration_hours,
        })

    def get_annual_statistics(self, station_id: str, format: str) -> Any:
        """Get annual statistics: degree days, annual means, climate zone.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
        """
        return self._get(f"/api/stations/{station_id}/statistics/{format}")

    def get_design_conditions(self, station_id: str, format: str) -> Any:
        """Get ASHRAE heating/cooling design temperatures and extremes.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
        """
        return self._get(f"/api/stations/{station_id}/design-conditions/{format}")

    def get_monthly_stats(self, station_id: str, format: str) -> Any:
        """Get monthly temperature/humidity/wind/degree-day statistics.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
        """
        return self._get(f"/api/stations/{station_id}/monthly/{format}")

    def query_hourly(self, station_id: str, format: str, month: Optional[int] = None, day: Optional[int] = None,
                      limit: int = 100) -> Any:
        """Query hourly weather records, optionally filtered by month/day.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
            month: Filter by month (1-12).
            day: Filter by day (1-31).
            limit: Max records returned (1-1000).
        """
        return self._get(f"/api/stations/{station_id}/hourly/{format}", {"month": month, "day": day, "limit": limit})

    def download_hourly(self, station_id: str, format: str, columns: Optional[str] = None) -> Any:
        """Download the full 8760 hourly weather records for a station/format.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
            columns: Comma-separated column subset, e.g. "hour,dry_bulb_temp_c".
        """
        return self._get(f"/api/stations/{station_id}/hourly/{format}/download", {"columns": columns})

    def get_daily_profile(self, station_id: str, format: str, month: int = 1) -> Any:
        """Get the average 24-hour temperature profile for a month.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
            month: Month number (1-12).
        """
        return self._get(f"/api/stations/{station_id}/daily-profile/{format}", {"month": month})

    def calculate_degree_days(self, station_id: str, format: str, base_temp: float = 18.0, heating: bool = True) -> Any:
        """Calculate degree days (HDD or CDD) with a custom base temperature.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
            base_temp: Base temperature in Celsius.
            heating: True for HDD, False for CDD.
        """
        return self._get(f"/api/stations/{station_id}/degree-days/{format}", {
            "base_temp": base_temp, "heating": heating,
        })

    def list_stations_by_zone(self, zone: str, zone_type: str = "necb") -> Any:
        """List all stations located in a climate zone.

        Args:
            zone: Zone identifier, e.g. "6" (NECB) or "6A" (ASHRAE).
            zone_type: "necb" or "ashrae".
        """
        return self._get(f"/api/climate-zones/{zone}/stations", {"zone_type": zone_type})

    def compare_formats(self, station_id: str, format1: str = "CWEC2020", format2: str = "NRCv1_TMY_GW1.5") -> Any:
        """Compare monthly averages between two climate scenarios (e.g. historical vs. future).

        Args:
            station_id: Station ID, e.g. "716280".
            format1: First format.
            format2: Second format.
        """
        return self._get(f"/api/stations/{station_id}/compare", {"format1": format1, "format2": format2})

    def get_stats(self) -> Any:
        """Get database-wide statistics: station count, storage mode, hourly-data coverage."""
        return self._get("/api/stats")

    def query_stations_by_metric(self, metric: str, format: str = "CWEC2020", order: str = "desc", limit: int = 20,
                                  province_code: Optional[str] = None, min_value: Optional[float] = None,
                                  max_value: Optional[float] = None) -> Any:
        """Rank/filter stations by a statistics metric (e.g. hottest/coldest, highest HDD).

        Args:
            metric: Metric name, e.g. "hdd_18c".
            format: Weather format, e.g. "CWEC2020".
            order: Sort order: "asc" or "desc".
            limit: Max results.
            province_code: Optional province filter.
            min_value: Optional minimum metric value.
            max_value: Optional maximum metric value.
        """
        return self._get("/api/stations/by-metric", {
            "metric": metric, "format": format, "order": order, "limit": limit,
            "province_code": province_code, "min_value": min_value, "max_value": max_value,
        })

    def compare_stations(self, station_ids: list[str], format: str = "CWEC2020") -> Any:
        """Compare statistics across multiple stations side-by-side.

        Args:
            station_ids: Station IDs to compare, e.g. ["716280", "716240"].
            format: Weather format, e.g. "CWEC2020".
        """
        return self._get("/api/stations/compare-multi", {"station_ids": station_ids, "format": format})

    def list_warming_levels(self, station_id: str) -> Any:
        """List available future-climate warming-level scenarios for a station.

        Args:
            station_id: Station ID, e.g. "716280".
        """
        return self._get(f"/api/stations/{station_id}/warming-levels")

    def analyze_climate_shift(self, station_id: str, base_format: Optional[str] = None) -> Any:
        """Analyze the projected climate shift (historical vs. future warming levels) for a station.

        Args:
            station_id: Station ID, e.g. "716280".
            base_format: Historical baseline format to compare against (defaults server-side if omitted).
        """
        return self._get(f"/api/stations/{station_id}/climate-shift", {"base_format": base_format})

    def get_climate_zone(self, station_id: str, format: str = "CWEC2020") -> Any:
        """Get the NECB/ASHRAE climate zone classification for a station/format.

        Args:
            station_id: Station ID, e.g. "716280".
            format: Weather format, e.g. "CWEC2020".
        """
        return self._get(f"/api/stations/{station_id}/climate-zone/{format}")


# =============================================================================
# building_stock namespace
# =============================================================================


class BuildingStockNamespace(_Namespace):
    """Canadian building footprints (NRCan), stats, energy surveys, NREL ComStock/ResStock."""

    _service_path = "building-stock"
    _service_name = "building_stock"

    def list_datasets(self) -> Any:
        """List available building stock datasets (e.g. nrcan-buildings)."""
        return self._get("/api/datasets")

    def get_dataset_info(self, dataset_id: str) -> Any:
        """Get dataset info: building count, coverage, provinces.

        Args:
            dataset_id: Dataset id, e.g. "nrcan-buildings".
        """
        return self._get(f"/api/datasets/{dataset_id}")

    def query_buildings(self, bbox: Optional[str] = None, lat: Optional[float] = None, lon: Optional[float] = None,
                         radius: Optional[float] = None, fsa: Optional[str] = None, csd: Optional[str] = None,
                         building_class: Optional[str] = None, min_area: Optional[float] = None,
                         min_height: Optional[float] = None, include_geometry: bool = False, limit: int = 100,
                         dataset_id: str = "nrcan-buildings") -> Any:
        """Query buildings by bbox, point+radius, FSA, or CSD (provide exactly one).

        Args:
            bbox: Bounding box "west,south,east,north".
            lat: Center latitude (used with lon+radius).
            lon: Center longitude (used with lat+radius).
            radius: Search radius in metres (default 1000 if lat/lon given).
            fsa: Forward Sortation Area code, e.g. "K1A".
            csd: Census Subdivision UID, e.g. "3506008".
            building_class: Building class filter, e.g. "single_family_residential".
            min_area: Minimum footprint area (m2).
            min_height: Minimum height (m).
            include_geometry: Include GeoJSON polygon footprint.
            limit: Max results (1-1000).
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get("/api/buildings", {
            "bbox": bbox, "lat": lat, "lon": lon, "radius": radius, "fsa": fsa, "csd": csd,
            "class": building_class, "min_area": min_area, "min_height": min_height,
            "include_geometry": include_geometry, "limit": limit, "dataset_id": dataset_id,
        })

    def get_building(self, feature_id: str, include_geometry: bool = False, dataset_id: str = "nrcan-buildings") -> Any:
        """Get a single building by feature ID.

        Args:
            feature_id: Building feature ID, e.g. "NRCan-ON-1234567".
            include_geometry: Include GeoJSON polygon footprint.
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get(f"/api/buildings/{feature_id}", {"include_geometry": include_geometry, "dataset_id": dataset_id})

    def get_stats_province(self, province_code: str, dataset_id: str = "nrcan-buildings") -> Any:
        """Get building statistics for a province.

        Args:
            province_code: Province code, e.g. "ON".
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get(f"/api/stats/province/{province_code}", {"dataset_id": dataset_id})

    def get_stats_fsa(self, fsa: str, dataset_id: str = "nrcan-buildings") -> Any:
        """Get building statistics for an FSA.

        Args:
            fsa: FSA code, e.g. "K1A".
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get(f"/api/stats/fsa/{fsa}", {"dataset_id": dataset_id})

    def get_stats_climate_zone(self, zone: str, dataset_id: str = "nrcan-buildings") -> Any:
        """Get building statistics for a climate zone.

        Args:
            zone: Climate zone, e.g. "6" or "7A".
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get(f"/api/stats/climate-zone/{zone}", {"dataset_id": dataset_id})

    def get_stats_csd(self, csd_uid: str, dataset_id: str = "nrcan-buildings") -> Any:
        """Get building statistics for a Census Subdivision (municipality).

        Args:
            csd_uid: StatsCan CSD UID, e.g. "3506008" (Ottawa).
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get(f"/api/stats/csd/{csd_uid}", {"dataset_id": dataset_id})

    def get_floor_space_summary(self, province: Optional[str] = None, fsa: Optional[str] = None,
                                 csd_uid: Optional[str] = None, climate_zone: Optional[str] = None,
                                 building_class: Optional[str] = None, dataset_id: str = "nrcan-buildings") -> Any:
        """Get aggregated gross floor area summary, with optional combinable filters.

        Args:
            province: Province code filter.
            fsa: FSA filter.
            csd_uid: CSD UID filter.
            climate_zone: Climate zone filter.
            building_class: Building class filter, e.g. "single_family_residential".
            dataset_id: Dataset id, defaults to "nrcan-buildings".
        """
        return self._get("/api/stats/floor-space", {
            "province": province, "fsa": fsa, "csd_uid": csd_uid, "climate_zone": climate_zone,
            "class": building_class, "dataset_id": dataset_id,
        })

    def list_surveys(self) -> Any:
        """List registered energy surveys (SCIEU, SHEU, ComStock, ResStock)."""
        return self._get("/api/surveys")

    def list_energy_survey_tables(self, survey_id: str) -> Any:
        """List tables in an energy survey.

        Args:
            survey_id: Survey id, e.g. "scieu-2019", "sheu-2019", "comstock-2024", "resstock-2024".
        """
        return self._get(f"/api/surveys/{survey_id}/tables")

    def get_energy_survey_table(self, survey_id: str, table_id: str) -> Any:
        """Get all data from a specific survey table.

        Args:
            survey_id: Survey id, e.g. "scieu-2019".
            table_id: Table id, e.g. "1.1".
        """
        return self._get(f"/api/surveys/{survey_id}/tables/{table_id}")

    def search_energy_surveys(self, survey_id: str, q: str, metric: Optional[str] = None, limit: int = 100) -> Any:
        """Search survey data by keyword.

        Args:
            survey_id: Survey id, e.g. "scieu-2019".
            q: Search keyword, e.g. "office".
            metric: Optional metric filter, e.g. "energy_gj".
            limit: Max results (1-500).
        """
        return self._get(f"/api/surveys/{survey_id}/search", {"q": q, "metric": metric, "limit": limit})

    def query_comstock_buildings(self, state: Optional[list[str]] = None, building_type: Optional[str] = None,
                                  hvac_type: Optional[str] = None, climate_zone: Optional[str] = None,
                                  limit: int = 50) -> Any:
        """Query NREL ComStock commercial building energy data (individual buildings via S3 Parquet).

        Args:
            state: US state codes, e.g. ["MN"].
            building_type: Building type filter, e.g. "SmallOffice".
            hvac_type: HVAC system type filter.
            climate_zone: ASHRAE climate zone filter, e.g. "6A".
            limit: Max results (1-1000).
        """
        return self._get("/api/comstock/buildings", {
            "state": state, "building_type": building_type, "hvac_type": hvac_type,
            "climate_zone": climate_zone, "limit": limit,
        })

    def get_comstock_building_types(self, state: Optional[list[str]] = None) -> Any:
        """Get available ComStock building types with sample counts.

        Args:
            state: US state codes filter, e.g. ["MN", "WI"].
        """
        return self._get("/api/comstock/building-types", {"state": state})

    def query_resstock_buildings(self, state: Optional[list[str]] = None, dwelling_type: Optional[str] = None,
                                  heating_fuel: Optional[str] = None, climate_zone: Optional[str] = None,
                                  limit: int = 50) -> Any:
        """Query NREL ResStock residential building energy data (individual buildings via S3 Parquet).

        Args:
            state: US state codes, e.g. ["MN"].
            dwelling_type: Dwelling type filter, e.g. "Single-Family Detached".
            heating_fuel: Heating fuel filter, e.g. "Natural Gas".
            climate_zone: ASHRAE climate zone filter, e.g. "6A".
            limit: Max results (1-1000).
        """
        return self._get("/api/resstock/buildings", {
            "state": state, "dwelling_type": dwelling_type, "heating_fuel": heating_fuel,
            "climate_zone": climate_zone, "limit": limit,
        })

    def get_resstock_dwelling_types(self, state: Optional[list[str]] = None) -> Any:
        """Get available ResStock dwelling types with sample counts.

        Args:
            state: US state codes filter, e.g. ["MN", "WI"].
        """
        return self._get("/api/resstock/dwelling-types", {"state": state})


# =============================================================================
# modelling namespace
# =============================================================================


class ModellingNamespace(_Namespace):
    """EnergyPlus/OpenStudio IDD schema lookup, output variables, EMS actuators, HPXML schema."""

    _service_path = "modelling"
    _service_name = "modelling"

    def list_idd_objects(self, source: Optional[str] = None, version: Optional[str] = None, limit: int = 100) -> Any:
        """List Input Data Dictionary object definitions.

        Args:
            source: "energyplus" or "openstudio".
            version: Version filter, e.g. "24.2".
            limit: Max results (1-1000).
        """
        return self._get("/api/idd", {"source": source, "version": version, "limit": limit})

    def get_idd_object(self, object_name: str, source: Optional[str] = None, version: Optional[str] = None) -> Any:
        """Get a specific IDD object with all fields.

        Args:
            object_name: Object name, e.g. "Zone" or "BuildingSurface:Detailed".
            source: "energyplus" or "openstudio".
            version: Version filter, e.g. "24.2".
        """
        return self._get(f"/api/idd/{object_name}", {"source": source, "version": version})

    def find_related_objects(self, object_name: str, source: Optional[str] = None, version: Optional[str] = None,
                              direction: str = "both") -> Any:
        """Find IDD objects related via reference/object-list links.

        Args:
            object_name: Object name, e.g. "Zone".
            source: "energyplus" or "openstudio".
            version: Version filter, e.g. "24.2".
            direction: "references", "referenced_by", or "both".
        """
        return self._get(f"/api/idd/{object_name}/related", {"source": source, "version": version, "direction": direction})

    def get_versions(self, source: Optional[str] = None) -> Any:
        """Get ingested IDD/schema versions.

        Args:
            source: Source filter, e.g. "energyplus_idd".
        """
        return self._get("/api/versions", {"source": source})

    def get_stats(self) -> Any:
        """Get database statistics: IDD object/field counts."""
        return self._get("/api/stats")

    def compare_versions(self, source: str, object_name: str, from_version: str, to_version: str) -> Any:
        """Compare an IDD object between two versions (fields added/removed/modified).

        Args:
            source: "energyplus" or "openstudio".
            object_name: Object name, e.g. "Zone".
            from_version: Source version, e.g. "24.2".
            to_version: Target version, e.g. "25.1".
        """
        return self._get(f"/api/compare/{source}/{object_name}", {"from_version": from_version, "to_version": to_version})

    def search_output_variables(self, q: str, version: Optional[str] = None, type: Optional[str] = None,
                                 units: Optional[str] = None, limit: int = 20) -> Any:
        """Search EnergyPlus output variables (FTS5 full-text search).

        Args:
            q: Search query.
            version: Version filter.
            type: Variable type: "Zone" or "HVAC".
            units: Units filter.
            limit: Max results (1-100).
        """
        return self._get("/api/output-variables", {"q": q, "version": version, "type": type, "units": units, "limit": limit})

    def get_output_variable(self, variable_name: str, version: Optional[str] = None) -> Any:
        """Get a specific EnergyPlus output variable by exact name.

        Args:
            variable_name: Output variable name.
            version: Version filter.
        """
        return self._get(f"/api/output-variables/{variable_name}", {"version": version})

    def list_ems_actuators(self, version: Optional[str] = None, component_type: Optional[str] = None,
                            limit: int = 100) -> Any:
        """List EnergyPlus EMS actuators, optionally filtered by component type.

        Args:
            version: Version filter.
            component_type: Component type filter.
            limit: Max results (1-500).
        """
        return self._get("/api/ems-actuators", {"version": version, "component_type": component_type, "limit": limit})

    def lookup_hpxml_element(self, element_name_or_path: str, version: Optional[str] = None) -> Any:
        """Look up an HPXML element by name or path, with children and attributes.

        Args:
            element_name_or_path: HPXML element name or full path.
            version: HPXML schema version filter.
        """
        return self._get(f"/api/hpxml/elements/{element_name_or_path}", {"version": version})

    def list_hpxml_children(self, parent_path: str, version: Optional[str] = None) -> Any:
        """List child elements of an HPXML path (tree navigation).

        Args:
            parent_path: Parent element path.
            version: HPXML schema version filter.
        """
        return self._get("/api/hpxml/children", {"parent_path": parent_path, "version": version})

    def search_hpxml(self, q: str, version: Optional[str] = None, limit: int = 20) -> Any:
        """Search HPXML elements by name or annotation.

        Args:
            q: Search query.
            version: HPXML schema version filter.
            limit: Max results (1-100).
        """
        return self._get("/api/hpxml/search", {"q": q, "version": version, "limit": limit})


# =============================================================================
# simulation namespace
# =============================================================================


class SimulationNamespace(_Namespace):
    """EnergyPlus/OpenStudio/HPXML simulation: submission, status, results, bulk jobs, conversions."""

    _service_path = "simulation"
    _service_name = "simulation"

    def get_upload_url(self, filename: str) -> Any:
        """Get a pre-signed URL for uploading a model file (IDF, OSM, or HPXML).

        Args:
            filename: Filename of the model to upload, e.g. "my_building.idf".
        """
        return self._post("/api/models/upload-url", params={"filename": filename})

    def get_weather_upload_url(
        self,
        filename: str,
        sha256_b64: Optional[str] = None,
    ) -> Any:
        """Get a pre-signed URL for uploading a caller-supplied EPW file.

        PUT the EPW bytes to the returned ``upload_url`` with every returned
        ``required_headers`` entry before passing ``weather_s3_key`` to submit().

        Args:
            filename: EPW filename, e.g. "custom.epw".
            sha256_b64: Optional base64-encoded SHA-256 digest enforced by S3.
        """
        body = {"filename": filename, "sha256_b64": sha256_b64}
        return self._post("/api/weather/upload-url", body)

    def submit(self, model_id: str, weather_station_id: Optional[str] = None, weather_format: Optional[str] = None,
               weather_s3_key: Optional[str] = None, workflow_type: str = "energyplus",
               engine_version: Optional[str] = None, queue: str = "auto",
               estimated_runtime_minutes: Optional[int] = None, idempotency_key: Optional[str] = None,
               options: Optional[dict] = None, phases: Optional[list[dict]] = None) -> Any:
        """Submit a new simulation job (async, returns 202 with a job_id to poll).

        Args:
            model_id: Previously uploaded model ID (see get_upload_url()).
            weather_station_id: Weather station ID, e.g. "716280".
            weather_format: Weather format, e.g. "CWEC2020".
            weather_s3_key: EPW key returned by get_weather_upload_url() after its
                PUT completes, or an existing shared weather-archive key. Overrides
                station/format and supplies the EPW only.
            workflow_type: "energyplus", "openstudio", "hpxml", "h2k_hpxml", or "custom".
            engine_version: Engine version, e.g. "24.1" (defaults to platform latest).
            queue: "auto", "spot", or "ondemand".
            estimated_runtime_minutes: Used by auto queue routing.
            idempotency_key: Optional idempotency key.
            options: Workflow options dict, e.g. {"apply_measures": True}.
            phases: Custom phases (only valid with workflow_type="custom"), each a dict like
                {"phase_type": "h2k_to_hpxml", "depends_on": [0]}.
        """
        body = {
            "model_id": model_id, "weather_station_id": weather_station_id, "weather_format": weather_format,
            "weather_s3_key": weather_s3_key, "workflow_type": workflow_type, "engine_version": engine_version,
            "queue": queue, "estimated_runtime_minutes": estimated_runtime_minutes,
            "idempotency_key": idempotency_key, "options": options or {}, "phases": phases,
        }
        return self._post("/api/simulations", {k: v for k, v in body.items() if v is not None})

    def list_simulations(self, limit: int = 50) -> Any:
        """List simulation jobs for the current user, newest first.

        Args:
            limit: Max results (<=200).
        """
        return self._get("/api/simulations", {"limit": limit})

    def get_status(self, job_id: str) -> Any:
        """Get the status of a simulation job.

        Args:
            job_id: Job ID.
        """
        return self._get(f"/api/simulations/{job_id}")

    def get_results(self, job_id: str) -> Any:
        """Get results for a completed simulation job: output file URLs and extracted metrics.

        Args:
            job_id: Job ID.
        """
        return self._get(f"/api/simulations/{job_id}/results")

    def cancel(self, job_id: str) -> Any:
        """Cancel a running simulation job.

        Args:
            job_id: Job ID.
        """
        return self._delete(f"/api/simulations/{job_id}")

    def get_progress(self, job_id: str) -> Any:
        """Get lifecycle, native engine progress, dates, and metrics.

        EnergyPlus percentages cover the simulation environments configured in
        the model rather than assuming a full year. Weather run periods can
        include the current simulated date; pure sizing can expose a stage and
        heartbeat without a percentage.

        Args:
            job_id: Job ID.
        """
        return self._get(f"/api/simulations/{job_id}/progress")

    def retry_phase(self, job_id: str, phase_id: str) -> Any:
        """Retry a failed phase; resets downstream phases too.

        Args:
            job_id: Job ID.
            phase_id: Phase ID to retry, e.g. "energyplus".
        """
        return self._post(f"/api/simulations/{job_id}/phases/{phase_id}/retry")

    def submit_bulk(self, manifest_s3_key: Optional[str] = None, items: Optional[list[dict]] = None,
                     idempotency_key: Optional[str] = None) -> Any:
        """Submit a bulk simulation job from a manifest or inline items (provide one).

        Args:
            manifest_s3_key: S3 key of a JSON manifest in the models bucket.
            items: Inline list of simulation items (max 100), each like {"model_id": "mdl_1", ...}.
            idempotency_key: Optional idempotency key.
        """
        body = {"manifest_s3_key": manifest_s3_key, "items": items, "idempotency_key": idempotency_key}
        return self._post("/api/simulations/bulk", {k: v for k, v in body.items() if v is not None})

    def get_bulk_status(self, bulk_id: str) -> Any:
        """Get the status of a bulk simulation submission.

        Args:
            bulk_id: Bulk submission ID.
        """
        return self._get(f"/api/simulations/bulk/{bulk_id}")

    def cancel_bulk(self, bulk_id: str) -> Any:
        """Cancel all remaining jobs in a bulk submission.

        Args:
            bulk_id: Bulk submission ID.
        """
        return self._delete(f"/api/simulations/bulk/{bulk_id}")

    def convert_h2k_to_hpxml(self, model_id: str, queue: str = "auto") -> Any:
        """Convert a Hot2000 (H2K) file to HPXML format (single-phase custom workflow).

        Args:
            model_id: Previously uploaded H2K model ID.
            queue: "auto", "spot", or "ondemand".
        """
        return self._post("/api/convert/h2k-to-hpxml", {"model_id": model_id, "queue": queue})

    def convert_hpxml_to_osm(self, model_id: str, queue: str = "auto") -> Any:
        """Convert an HPXML file to an OpenStudio Model (OSM) (single-phase custom workflow).

        Args:
            model_id: Previously uploaded HPXML model ID.
            queue: "auto", "spot", or "ondemand".
        """
        return self._post("/api/convert/hpxml-to-osm", {"model_id": model_id, "queue": queue})

    def convert_osm_to_idf(self, model_id: str, queue: str = "auto") -> Any:
        """Convert an OpenStudio Model (OSM) to an EnergyPlus IDF (single-phase custom workflow).

        Args:
            model_id: Previously uploaded OSM model ID.
            queue: "auto", "spot", or "ondemand".
        """
        return self._post("/api/convert/osm-to-idf", {"model_id": model_id, "queue": queue})


# =============================================================================
# Top-level client
# =============================================================================


class HbixClient:
    """Entry point for the hbix building-energy REST APIs.

    Exposes one namespace per service:
        client.codes, client.geocoding, client.weather,
        client.building_stock, client.modelling, client.simulation

    Example:
        client = HbixClient()
        client.codes.search("necb", "fenestration")
        client.weather.query_stations_by_metric("hdd_18c", limit=3)
    """

    def __init__(self, base_url: Optional[str] = None, api_key: Optional[str] = None):
        self.base_url = (base_url or os.getenv("HBIX_API_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.api_key = api_key or os.getenv("HBIX_API_KEY")

        self._transport = _Transport(self.base_url, self.api_key)

        self.codes = CodesNamespace(self._transport)
        self.geocoding = GeocodingNamespace(self._transport)
        self.weather = WeatherNamespace(self._transport)
        self.building_stock = BuildingStockNamespace(self._transport)
        self.modelling = ModellingNamespace(self._transport)
        self.simulation = SimulationNamespace(self._transport)

    def discover(self) -> Any:
        """List available hbix services and a one-line purpose for each.

        Tries ``<base_url>/llms.txt`` first; falls back to a hardcoded
        service directory if that isn't reachable (e.g. not deployed yet).
        """
        try:
            text = self._transport.get_text("/llms.txt")
            return {"source": "llms.txt", "content": text}
        except Exception:
            return {"source": "fallback", "services": _FALLBACK_SERVICES}

    def __repr__(self) -> str:
        return f"HbixClient(base_url={self.base_url!r}, api_key={'set' if self.api_key else None!r})"


# =============================================================================
# Smoke test / selftest
# =============================================================================


def _selftest() -> None:
    """Offline check: client constructs and namespace methods build URLs correctly. No network calls."""
    client = HbixClient(base_url="https://example.test/prod", api_key="test-key")
    assert client.base_url == "https://example.test/prod"
    assert client.api_key == "test-key"

    namespaces = [client.codes, client.geocoding, client.weather,
                  client.building_stock, client.modelling, client.simulation]
    total_methods = 0
    for ns in namespaces:
        methods = [
            name for name, fn in inspect.getmembers(ns, predicate=inspect.ismethod)
            if not name.startswith("_") and name != "discover"
        ]
        assert methods, f"{ns.__class__.__name__} has no public methods"
        total_methods += len(methods)

    # URL building sanity checks (no network I/O).
    t = client._transport
    assert t._build_url("/api/codes") == "https://example.test/prod/api/codes"
    assert t._build_url("/api/necb/sections", {"limit": 20, "edition": None}) == \
        "https://example.test/prod/api/necb/sections?limit=20"

    # Auth error without a key.
    bare = HbixClient(base_url="https://example.test/prod", api_key="")
    try:
        bare._transport._headers(require_auth=True)
    except HbixAuthError:
        pass
    else:
        raise AssertionError("expected HbixAuthError when no api_key is configured")

    print(f"selftest OK: 6 namespaces, {total_methods} total methods, URL building verified.")


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        _selftest()
    else:
        try:
            client = HbixClient()
            print(client.discover())
        except Exception as e:  # pragma: no cover - best-effort smoke print
            print(f"discover() failed (this is fine without network/API key): {e}")
