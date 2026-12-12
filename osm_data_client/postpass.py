"""Experimental PostPass client and SQL query builder for OpenStreetMap data.

Translates HOT Raw Data API filter JSON configurations into PostgreSQL/PostGIS
SQL queries targeting PostPass's osm2pgsql flex schema (`postpass_point`,
`postpass_line`, `postpass_polygon`, and combined views) and executes them
against a PostPass interpreter endpoint, always returning GeoJSON.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from aiohttp import ClientResponseError, ClientSession

from .exceptions import APIRequestError, ValidationError
from .models import (
    FilterDict,
    GeometryInput,
    RawDataApiMetadata,
    RawDataClientConfig,
    RawDataOutputOptions,
    RequestParams,
)
from .processing import RawDataResult

log = logging.getLogger(__name__)

DEFAULT_POSTPASS_URL = "https://postpass.geofabrik.de/api/0.2/interpreter"

_GEOMETRY_ORDER = ("point", "line", "polygon")

_POSTPASS_TABLES: dict[tuple[str, ...], str] = {
    ("point",): "postpass_point",
    ("line",): "postpass_line",
    ("polygon",): "postpass_polygon",
    ("point", "line"): "postpass_pointline",
    ("point", "polygon"): "postpass_pointpolygon",
    ("line", "polygon"): "postpass_linepolygon",
    ("point", "line", "polygon"): "postpass_pointlinepolygon",
}


def _escape_sql_literal(value: str) -> str:
    """Escape single quotes for a PostgreSQL string literal."""
    return value.replace("'", "''")


def _sanitize_column_name(column: str) -> str:
    """Sanitize an OSM tag key into a safe PostgreSQL column alias."""
    sanitized = re.sub(r"\s+", "_", column.strip())
    sanitized = sanitized.replace(":", "_").replace("-", "_")
    sanitized = sanitized.replace('"', '""')
    return f'"{sanitized}"'


def _normalize_geometry_types(geometry_type: list[str] | None) -> list[str]:
    """Validate and normalize requested geometry types in canonical order."""
    if geometry_type is None:
        return list(_GEOMETRY_ORDER)

    if not isinstance(geometry_type, list) or len(geometry_type) == 0:
        raise ValidationError(
            f"geometryType must be a non-empty list of values from {list(_GEOMETRY_ORDER)}"
        )

    normalized: set[str] = set()
    for geom in geometry_type:
        if not isinstance(geom, str):
            raise ValidationError(
                f"Invalid geometry type {geom!r}; must be one of {list(_GEOMETRY_ORDER)}"
            )
        lower = geom.strip().lower()
        if lower not in _GEOMETRY_ORDER:
            raise ValidationError(
                f"Invalid geometry type {geom!r}; must be one of {list(_GEOMETRY_ORDER)}"
            )
        normalized.add(lower)

    return [g for g in _GEOMETRY_ORDER if g in normalized]


def _parse_filters_input(
    filters: FilterDict | dict[str, Any] | str | None,
) -> dict[str, Any] | None:
    """Accept filters as a dict or JSON string and validate structure."""
    if filters is None:
        return None
    if isinstance(filters, str):
        try:
            parsed = json.loads(filters)
        except json.JSONDecodeError as ex:
            raise ValidationError("Invalid filter JSON string") from ex
        if not isinstance(parsed, dict):
            raise ValidationError("Filter JSON must decode to an object")
        return parsed
    if not isinstance(filters, dict):
        raise ValidationError("filters must be a dictionary or JSON string")
    return filters


def _build_tag_condition(key: str, value: Any) -> str:
    """Build a single PostgreSQL jsonb condition for an OSM tag key/value spec."""
    escaped_key = _escape_sql_literal(key.strip())

    if value is None:
        return f"tags ? '{escaped_key}'"

    if isinstance(value, str):
        stripped = value.strip()
        if stripped in ("", "*"):
            return f"tags ? '{escaped_key}'"
        return f"tags->>'{escaped_key}' = '{_escape_sql_literal(stripped)}'"

    if isinstance(value, list):
        cleaned = [str(v).strip() for v in value if str(v).strip() != ""]
        if len(cleaned) == 0 or cleaned == ["*"]:
            return f"tags ? '{escaped_key}'"
        if len(cleaned) == 1:
            return f"tags->>'{escaped_key}' = '{_escape_sql_literal(cleaned[0])}'"
        quoted = ", ".join(f"'{_escape_sql_literal(v)}'" for v in cleaned)
        return f"tags->>'{escaped_key}' IN ({quoted})"

    raise ValidationError(f"Unsupported tag filter value for key {key!r}: {value!r}")


def build_tag_filter(tag_filter: dict[str, Any]) -> str:
    """Build a PostgreSQL WHERE predicate from a raw-data-api tag filter dict.

    Supports both:
    - Raw Data API `join_or` / `join_and` form:
      `{"join_or": {"building": [], "amenity": ["school"]}, "join_and": {"access": ["yes"]}}`
    - Shorthand direct key/value form used by `raw-data-api-py`:
      `{"building": [], "amenity": ["hospital", "clinic"]}`
    """
    if not tag_filter:
        return ""

    if not isinstance(tag_filter, dict):
        raise ValidationError("Tag filter must be a dictionary")

    has_join_keys = "join_or" in tag_filter or "join_and" in tag_filter
    if has_join_keys:
        clauses: list[str] = []
        join_or = tag_filter.get("join_or")
        if join_or:
            if not isinstance(join_or, dict):
                raise ValidationError("'join_or' must be a dictionary")
            or_parts = [_build_tag_condition(k, v) for k, v in join_or.items()]
            if or_parts:
                clauses.append(
                    f"({' OR '.join(or_parts)})" if len(or_parts) > 1 else or_parts[0]
                )

        join_and = tag_filter.get("join_and")
        if join_and:
            if not isinstance(join_and, dict):
                raise ValidationError("'join_and' must be a dictionary")
            and_parts = [_build_tag_condition(k, v) for k, v in join_and.items()]
            if and_parts:
                clauses.append(
                    f"({' AND '.join(and_parts)})"
                    if len(and_parts) > 1
                    else and_parts[0]
                )

        # Combine join_or and join_and groups with AND when both are present,
        # matching standard boolean composition (or single clause if only one).
        return " AND ".join(clauses)

    direct_parts = [_build_tag_condition(k, v) for k, v in tag_filter.items()]
    return " OR ".join(direct_parts)


def _expand_attribute_columns(columns: list[str] | None) -> list[str]:
    """Expand comma-separated attribute entries and strip whitespace."""
    if not columns:
        return []
    expanded: list[str] = []
    for col in columns:
        for part in str(col).split(","):
            stripped = part.strip()
            if stripped and stripped not in expanded:
                expanded.append(stripped)
    return expanded


def _build_select_clause(
    columns: list[str],
    centroid: bool = False,
) -> str:
    """Build the PostPass SELECT column list."""
    geom_expr = "ST_Centroid(geom) AS geom" if centroid else "geom"

    if not columns or "*" in columns:
        return f"osm_id, osm_type, tags, {geom_expr}"

    select_parts = ["osm_id", "osm_type"]
    for col in columns:
        escaped = _escape_sql_literal(col)
        alias = _sanitize_column_name(col)
        select_parts.append(f"tags->>'{escaped}' AS {alias}")
    select_parts.append(geom_expr)
    return ", ".join(select_parts)


def _build_spatial_filter(geometry: GeometryInput, use_st_within: bool = True) -> str:
    """Build a PostGIS spatial filter predicate in EPSG:4326."""
    geom_json = _escape_sql_literal(
        json.dumps(geometry.to_dict(), separators=(",", ":"))
    )
    spatial_fn = "ST_Within" if use_st_within else "ST_Intersects"
    return (
        f"{spatial_fn}(geom, "
        f"ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON('{geom_json}'), 4326)))"
    )


def build_postpass_query(
    geometry: GeometryInput,
    filters: FilterDict | dict[str, Any] | str | None = None,
    geometry_type: list[str] | None = None,
    centroid: bool = False,
    use_st_within: bool = True,
) -> str:
    """Build a PostPass SQL query from a geometry and raw-data-api filter config.

    PostPass wraps the submitted SQL in `SELECT ST_AsGeoJSON(t.*) FROM (<sql>) AS t`,
    so the generated query selects raw columns including `geom` directly from the
    PostPass tables/views.

    Args:
        geometry: Validated GeoJSON Polygon or MultiPolygon input.
        filters: Optional raw-data-api filter config dict or JSON string.
        geometry_type: Optional subset of `["point", "line", "polygon"]`.
        centroid: If True, return `ST_Centroid(geom) AS geom`.
        use_st_within: If True use `ST_Within`, otherwise `ST_Intersects`.

    Returns:
        SQL query string ready for the PostPass `/interpreter` endpoint.
    """
    geom_types = _normalize_geometry_types(geometry_type)
    parsed_filters = _parse_filters_input(filters) or {}

    tags_cfg = parsed_filters.get("tags") or {}
    attrs_cfg = parsed_filters.get("attributes") or {}

    if not isinstance(tags_cfg, dict):
        raise ValidationError("filters['tags'] must be a dictionary")
    if not isinstance(attrs_cfg, dict):
        raise ValidationError("filters['attributes'] must be a dictionary")

    all_geom_tags = tags_cfg.get("all_geometry")
    all_geom_attrs = _expand_attribute_columns(attrs_cfg.get("all_geometry"))

    per_type_tags: dict[str, str] = {}
    per_type_attrs: dict[str, list[str]] = {}

    for gtype in geom_types:
        specific_tags = tags_cfg.get(gtype)
        effective_tags = specific_tags if specific_tags is not None else all_geom_tags
        per_type_tags[gtype] = (
            build_tag_filter(effective_tags) if effective_tags else ""
        )

        specific_attrs = attrs_cfg.get(gtype)
        if specific_attrs is not None:
            per_type_attrs[gtype] = _expand_attribute_columns(specific_attrs)
        else:
            per_type_attrs[gtype] = list(all_geom_attrs)

    spatial_filter = _build_spatial_filter(geometry, use_st_within=use_st_within)

    # Check if all requested geometry types share the same tag predicate and columns.
    unique_tag_filters = set(per_type_tags.values())
    unique_attr_lists = {tuple(per_type_attrs[g]) for g in geom_types}

    if len(unique_tag_filters) == 1 and len(unique_attr_lists) == 1:
        table_name = _POSTPASS_TABLES[tuple(geom_types)]
        select_clause = _build_select_clause(
            per_type_attrs[geom_types[0]], centroid=centroid
        )
        tag_predicate = per_type_tags[geom_types[0]]
        where_clause = (
            f"{spatial_filter} AND ({tag_predicate})"
            if tag_predicate
            else spatial_filter
        )
        return f"SELECT {select_clause} FROM {table_name} WHERE {where_clause}"

    # When combining heterogeneous per-geometry queries with UNION ALL, align the
    # SELECT column schema across branches so PostgreSQL UNION ALL always succeeds.
    if any(not cols or "*" in cols for cols in per_type_attrs.values()):
        unified_columns: list[str] = []
    else:
        unified_columns = []
        for gtype in geom_types:
            for col in per_type_attrs[gtype]:
                if col not in unified_columns:
                    unified_columns.append(col)

    select_clause = _build_select_clause(unified_columns, centroid=centroid)

    subqueries: list[str] = []
    for gtype in geom_types:
        table_name = _POSTPASS_TABLES[(gtype,)]
        tag_predicate = per_type_tags[gtype]
        where_clause = (
            f"{spatial_filter} AND ({tag_predicate})"
            if tag_predicate
            else spatial_filter
        )
        subqueries.append(
            f"SELECT {select_clause} FROM {table_name} WHERE {where_clause}"
        )

    return " UNION ALL ".join(subqueries)


class PostPassAPI:
    """Async HTTP client for a PostPass interpreter endpoint."""

    def __init__(
        self,
        postpass_url: str = DEFAULT_POSTPASS_URL,
        headers: dict[str, str] | None = None,
    ):
        """Initialize the PostPass API client.

        Args:
            postpass_url: PostPass interpreter endpoint URL.
            headers: Optional extra HTTP headers.
        """
        self.postpass_url = postpass_url
        self.headers = {
            "Accept": "application/json",
            "User-Agent": "raw-data-api-py",
            **(headers or {}),
        }

    async def execute_query(self, sql_query: str) -> dict[str, Any]:
        """Execute a SQL query on PostPass and return the GeoJSON response.

        Args:
            sql_query: PostgreSQL/PostGIS SQL query string.

        Returns:
            GeoJSON FeatureCollection dictionary.

        Raises:
            APIRequestError: If the PostPass request fails.
        """
        log.debug("Executing PostPass SQL query: %s", sql_query)
        form_data = {
            "data": sql_query,
            "options[geojson]": "true",
        }

        async with ClientSession() as session:
            try:
                async with session.post(
                    self.postpass_url,
                    data=form_data,
                    headers=self.headers,
                ) as response:
                    if response.status >= 400:
                        error_text = await response.text()
                        log.error(
                            "PostPass request failed with status %d: %s",
                            response.status,
                            error_text,
                        )
                        raise APIRequestError(response.status, {"error": error_text})

                    data = await response.json(content_type=None)
                    return data
            except APIRequestError:
                raise
            except ClientResponseError as ex:
                log.error("PostPass client error: %s", str(ex))
                raise APIRequestError(ex.status, {}, str(ex)) from ex
            except Exception as ex:
                log.error("Unexpected error in PostPass request: %s", str(ex))
                raise APIRequestError(0, {}, str(ex)) from ex


async def get_postpass_data(
    geometry: dict[str, Any] | str,
    filters: FilterDict | dict[str, Any] | str | None = None,
    output_options: RawDataOutputOptions | None = None,
    config: RawDataClientConfig | None = None,
    **kwargs,
) -> RawDataResult | dict[str, Any]:
    """Fetch OpenStreetMap data via PostPass using raw-data-api filter syntax.

    PostPass always returns GeoJSON, so the output format is hardcoded to
    `"geojson"`.

    Args:
        geometry: GeoJSON Polygon/MultiPolygon dict, FeatureCollection, or JSON string.
        filters: Optional raw-data-api filter config dict or JSON string.
        output_options: Options controlling whether to write the GeoJSON to disk
            (`download_file=True`, default) or return the GeoJSON dict directly
            (`download_file=False`).
        config: Optional `RawDataClientConfig` (uses `postpass_api_url` and
            `output_directory`).
        **kwargs: Additional raw-data-api-compatible options:
            - `fileName` / `file_name`: Output filename stem (default: `"osm_export"`).
            - `geometryType` / `geometry_type`: List of geometry types
              (`"point"`, `"line"`, `"polygon"`).
            - `centroid`: Return feature centroids (default: `False`).
            - `use_st_within`: Use `ST_Within` instead of `ST_Intersects` (default: `True`).
            - `postpass_url`: Override the PostPass interpreter endpoint URL.

    Returns:
        `RawDataResult` pointing to the saved `.geojson` file when
        `output_options.download_file` is True, or the GeoJSON `dict` directly
        when `download_file` is False.

    Raises:
        ValidationError: If geometry, filters, or parameters are invalid.
        APIRequestError: If the PostPass HTTP request fails.
    """
    client_config = config or RawDataClientConfig.default()
    options = output_options or RawDataOutputOptions.default()

    postpass_url = kwargs.pop("postpass_url", client_config.postpass_api_url)

    # Hardcode geojson output for PostPass, ignoring any caller override.
    kwargs.pop("outputType", None)
    kwargs.pop("output_type", None)
    kwargs.pop("bindZip", None)
    kwargs.pop("bind_zip", None)

    if filters is not None:
        kwargs["filters"] = filters

    geometry_input = GeometryInput.from_input(geometry)
    params = RequestParams.from_kwargs(
        outputType="geojson",
        bindZip=False,
        **kwargs,
    )

    sql_query = build_postpass_query(
        geometry=geometry_input,
        filters=params.filters,
        geometry_type=params.geometry_type,
        centroid=params.centroid,
        use_st_within=params.use_st_within,
    )

    api = PostPassAPI(postpass_url=postpass_url)
    geojson_data = await api.execute_query(sql_query)

    if not options.download_file:
        return geojson_data

    output_path = client_config.output_directory / f"{params.file_name}.geojson"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    serialized = json.dumps(geojson_data)
    output_path.write_text(serialized, encoding="utf-8")

    metadata = RawDataApiMetadata(
        task_id="postpass",
        format_ext="geojson",
        timestamp=datetime.now(timezone.utc).isoformat(),
        size_bytes=len(serialized.encode("utf-8")),
        file_name=params.file_name,
        download_url=postpass_url,
        is_zipped=False,
    )

    return RawDataResult(
        metadata=metadata,
        path=output_path,
        data=geojson_data,
        extracted=False,
    )
