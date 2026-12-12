"""Unit tests for the experimental PostPass client and SQL query builder."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from osm_data_client import (
    DEFAULT_POSTPASS_URL,
    PostPassAPI,
    RawDataClient,
    RawDataClientConfig,
    RawDataOutputOptions,
    build_postpass_query,
    get_postpass_data,
)
from osm_data_client.exceptions import APIRequestError, ValidationError
from osm_data_client.models import GeometryInput
from osm_data_client.postpass import build_tag_filter

SAMPLE_POLYGON = {
    "type": "Polygon",
    "coordinates": [
        [
            [-73.9851, 40.7572],
            [-73.9850, 40.7572],
            [-73.9850, 40.7573],
            [-73.9851, 40.7573],
            [-73.9851, 40.7572],
        ]
    ],
}

SAMPLE_GEOJSON = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-73.98505, 40.75725]},
            "properties": {
                "osm_id": 12345,
                "osm_type": "N",
                "tags": {"building": "yes"},
            },
        }
    ],
}


def _mock_post_session(status: int = 200, json_data=None, text_data: str = ""):
    """Build a mock aiohttp ClientSession context manager for POST requests."""
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=json_data)
    response.text = AsyncMock(return_value=text_data)

    post_cm = MagicMock()
    post_cm.__aenter__ = AsyncMock(return_value=response)
    post_cm.__aexit__ = AsyncMock(return_value=None)

    session = MagicMock()
    session.post = MagicMock(return_value=post_cm)

    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=None)
    return session_cm, session


class TestBuildTagFilter:
    """Tests for translating raw-data-api tag filter specs to PostgreSQL jsonb SQL."""

    def test_shorthand_key_existence(self):
        assert build_tag_filter({"building": []}) == "tags ? 'building'"
        assert build_tag_filter({"building": ["*"]}) == "tags ? 'building'"
        assert build_tag_filter({"building": None}) == "tags ? 'building'"

    def test_shorthand_single_and_multi_values(self):
        assert (
            build_tag_filter({"amenity": ["school"]}) == "tags->>'amenity' = 'school'"
        )
        assert (
            build_tag_filter({"amenity": ["hospital", "clinic"]})
            == "tags->>'amenity' IN ('hospital', 'clinic')"
        )

    def test_shorthand_multiple_keys_joined_with_or(self):
        sql = build_tag_filter({"building": [], "amenity": ["school"]})
        assert sql == "tags ? 'building' OR tags->>'amenity' = 'school'"

    def test_join_or_and_join_and(self):
        sql = build_tag_filter(
            {
                "join_or": {"building": [], "amenity": ["school", "clinic"]},
                "join_and": {"access": ["yes"], "name": []},
            }
        )
        assert sql == (
            "(tags ? 'building' OR tags->>'amenity' IN ('school', 'clinic')) "
            "AND (tags->>'access' = 'yes' AND tags ? 'name')"
        )

    def test_sql_literal_escaping(self):
        sql = build_tag_filter({"name": ["O'Brien's"]})
        assert sql == "tags->>'name' = 'O''Brien''s'"

    def test_invalid_tag_filter_value_raises(self):
        with pytest.raises(ValidationError):
            build_tag_filter({"building": 123})


class TestBuildPostpassQuery:
    """Tests for generating PostPass SQL queries from raw-data-api inputs."""

    def test_default_uses_combined_view_and_st_within(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        sql = build_postpass_query(
            geom, filters={"tags": {"all_geometry": {"building": []}}}
        )
        assert sql.startswith(
            "SELECT osm_id, osm_type, tags, geom FROM postpass_pointlinepolygon WHERE "
        )
        assert "ST_Within(geom, ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(" in sql
        assert "AND (tags ? 'building')" in sql

    def test_geometry_type_subset_selects_matching_table_or_view(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        sql_poly = build_postpass_query(geom, geometry_type=["polygon"])
        assert "FROM postpass_polygon WHERE" in sql_poly

        sql_pt_poly = build_postpass_query(geom, geometry_type=["polygon", "point"])
        assert "FROM postpass_pointpolygon WHERE" in sql_pt_poly

    def test_use_st_intersects_and_centroid(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        sql = build_postpass_query(
            geom,
            geometry_type=["polygon"],
            centroid=True,
            use_st_within=False,
        )
        assert "SELECT osm_id, osm_type, tags, ST_Centroid(geom) AS geom" in sql
        assert "ST_Intersects(geom," in sql

    def test_explicit_attributes_sanitized(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        sql = build_postpass_query(
            geom,
            filters={
                "tags": {"all_geometry": {"building": []}},
                "attributes": {"all_geometry": ["name", "building:levels, roof-shape"]},
            },
            geometry_type=["polygon"],
        )
        assert (
            "SELECT osm_id, osm_type, tags->>'name' AS \"name\", "
            "tags->>'building:levels' AS \"building_levels\", "
            "tags->>'roof-shape' AS \"roof_shape\", geom "
            "FROM postpass_polygon" in sql
        )

    def test_heterogeneous_per_geometry_filters_use_union_all(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        sql = build_postpass_query(
            geom,
            filters={
                "tags": {
                    "point": {"amenity": ["hospital"]},
                    "polygon": {"building": []},
                },
                "attributes": {
                    "point": ["name"],
                    "polygon": ["building:levels"],
                },
            },
            geometry_type=["point", "polygon"],
        )
        assert " UNION ALL " in sql
        assert "FROM postpass_point WHERE" in sql
        assert "FROM postpass_polygon WHERE" in sql
        assert "tags->>'amenity' = 'hospital'" in sql
        assert "tags ? 'building'" in sql
        # Both branches share the unified column list so UNION ALL is valid SQL
        assert sql.count("tags->>'name' AS \"name\"") == 2
        assert sql.count("tags->>'building:levels' AS \"building_levels\"") == 2

    def test_filters_as_json_string(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        filter_json = json.dumps({"tags": {"all_geometry": {"highway": ["primary"]}}})
        sql = build_postpass_query(geom, filters=filter_json, geometry_type=["line"])
        assert "FROM postpass_line WHERE" in sql
        assert "tags->>'highway' = 'primary'" in sql

    def test_invalid_geometry_type_raises(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        with pytest.raises(ValidationError, match="Invalid geometry type"):
            build_postpass_query(geom, geometry_type=["invalid"])

    def test_invalid_filter_json_raises(self):
        geom = GeometryInput.from_input(SAMPLE_POLYGON)
        with pytest.raises(ValidationError, match="Invalid filter JSON"):
            build_postpass_query(geom, filters="{not valid json")


class TestPostPassAPIAndClient:
    """Tests for PostPassAPI HTTP execution and get_postpass_data."""

    @pytest.mark.asyncio
    async def test_execute_query_posts_form_data(self):
        session_cm, session = _mock_post_session(status=200, json_data=SAMPLE_GEOJSON)

        with patch("osm_data_client.postpass.ClientSession", return_value=session_cm):
            api = PostPassAPI()
            result = await api.execute_query("SELECT osm_id, geom FROM postpass_point")

        assert result == SAMPLE_GEOJSON
        session.post.assert_called_once()
        call_args = session.post.call_args
        assert call_args.args[0] == DEFAULT_POSTPASS_URL
        assert call_args.kwargs["data"] == {
            "data": "SELECT osm_id, geom FROM postpass_point",
            "options[geojson]": "true",
        }

    @pytest.mark.asyncio
    async def test_execute_query_http_error_raises(self):
        session_cm, _ = _mock_post_session(status=400, text_data="syntax error in SQL")

        with patch("osm_data_client.postpass.ClientSession", return_value=session_cm):
            api = PostPassAPI()
            with pytest.raises(APIRequestError) as excinfo:
                await api.execute_query("BAD SQL")

        assert excinfo.value.status_code == 400
        assert "syntax error in SQL" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_get_postpass_data_writes_geojson_file(self, tmp_path):
        session_cm, _ = _mock_post_session(status=200, json_data=SAMPLE_GEOJSON)
        config = RawDataClientConfig(output_directory=tmp_path)

        with patch("osm_data_client.postpass.ClientSession", return_value=session_cm):
            result = await get_postpass_data(
                SAMPLE_POLYGON,
                filters={"tags": {"all_geometry": {"building": []}}},
                config=config,
                fileName="my_buildings",
                outputType="shp",  # should be ignored and hardcoded to geojson
                bindZip=True,  # should be ignored for PostPass
            )

        assert result.exists()
        assert result.path == tmp_path / "my_buildings.geojson"
        assert result.metadata.format_ext == "geojson"
        assert result.metadata.is_zipped is False
        assert result.data == SAMPLE_GEOJSON
        assert json.loads(result.path.read_text(encoding="utf-8")) == SAMPLE_GEOJSON

    @pytest.mark.asyncio
    async def test_get_postpass_data_in_memory_via_client(self):
        session_cm, _ = _mock_post_session(status=200, json_data=SAMPLE_GEOJSON)
        client = RawDataClient(
            RawDataClientConfig(
                postpass_api_url="https://postpass.example/api/interpreter"
            )
        )

        with patch("osm_data_client.postpass.ClientSession", return_value=session_cm):
            result = await client.get_postpass_data(
                SAMPLE_POLYGON,
                filters={"tags": {"all_geometry": {"building": []}}},
                output_options=RawDataOutputOptions(download_file=False),
            )

        assert result == SAMPLE_GEOJSON

    @pytest.mark.asyncio
    async def test_get_postpass_data_invalid_geometry_raises(self):
        with pytest.raises(ValidationError, match="Geometry type"):
            await get_postpass_data({"type": "Point", "coordinates": [0, 0]})
