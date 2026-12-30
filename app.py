"""屏東縣 YouBike 即時監控地圖。

將本檔放在 GISprog 專案根目錄，執行：solara run app.py
可用環境變數 YOUBIKE_PROJECT_ROOT、YOUBIKE_STATION_CSV 與
YOUBIKE_TOWN_SHP 指定專案根目錄、站點 CSV 及鄉鎮界線檔。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import geopandas as gpd
import leafmap.leafmap as leafmap
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import solara
import ipyvue
import traitlets
from ipyleaflet import Circle, FullScreenControl, GeoJSON, Marker, ScaleControl, TileLayer
from shapely.geometry import Point

import tdx
import history

TAIPEI_TZ = timezone(timedelta(hours=8))
ALL_TOWNS = "屏東縣（全縣）"
COUNTY_CODE = "PingtungCounty"
MAP_STATION_LAYER = "YouBike 站點（點擊查看）"
地點類型選項 = ["住家", "學校", "捷運站", "公車站", "補習班", "其他"]
搜尋半徑選項 = [100, 250, 500, 750, 1000]
瀏覽器儲存鍵 = "pingtung-youbike-project-v2"


class _瀏覽器儲存Widget(ipyvue.VueTemplate):
    """使用目前網址的瀏覽器 localStorage，保存地點與使用者快照。"""
    template = """
<template>
    <div style="display:none"></div>
</template>
<script>
export default {
    mounted() {
        this.讀取資料();
    },
    watch: {
        payload: {
            deep: true,
            handler(payload) {
                if (payload.action === "save") {
                    this.保存資料(payload.data);
                } else if (payload.action === "clear") {
                    window.localStorage.removeItem(this.payload.key);
                    this.stored_json = JSON.stringify({"places": [], "snapshots": [], "custom_station_names": {}, "favorite_station_uids": []});
                }
            }
        }
    },
    methods: {
        讀取資料() {
            try {
                const value = window.localStorage.getItem(this.payload.key);
                this.stored_json = value || JSON.stringify({"places": [], "snapshots": [], "custom_station_names": {}, "favorite_station_uids": []});
                this.storage_ready = true;
            } catch (error) {
                this.error = "瀏覽器儲存讀取失敗：" + error.message;
                this.storage_ready = true;
            }
        },
        保存資料(data) {
            try {
                window.localStorage.setItem(this.payload.key, JSON.stringify(data));
                this.stored_json = JSON.stringify(data);
                this.error = "";
            } catch (error) {
                this.error = "瀏覽器儲存空間不足或無法寫入：" + error.message;
            }
        }
    }
}
</script>
"""
    payload = traitlets.Dict(default_value={"action": "load", "key": 瀏覽器儲存鍵}).tag(sync=True)
    stored_json = traitlets.Unicode("").tag(sync=True)
    storage_ready = traitlets.Bool(False).tag(sync=True)
    error = traitlets.Unicode("").tag(sync=True)


def _解析瀏覽器儲存(text: str) -> dict[str, Any]:
    """解析瀏覽器 JSON；格式錯誤或欄位缺漏時一律回傳空地點與空快照。"""
    if not text:
        return {"places": [], "snapshots": [], "custom_station_names": {}}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"places": [], "snapshots": [], "custom_station_names": {}}
    if not isinstance(data, dict):
        return {"places": [], "snapshots": [], "custom_station_names": {}}
    places = data.get("places")
    snapshots = data.get("snapshots")
    custom_station_names = data.get("custom_station_names")
    favorite_station_uids = data.get("favorite_station_uids")
    return {
        "places": places if isinstance(places, list) else [],
        "snapshots": snapshots if isinstance(snapshots, list) else [],
        "custom_station_names": (
            custom_station_names if isinstance(custom_station_names, dict) else {}
        ),
        "favorite_station_uids": (
            favorite_station_uids if isinstance(favorite_station_uids, list) else []
        ),
    }


@solara.component
def _瀏覽器儲存(payload: dict, set_saved_data: Any, set_storage_error: Any = None):
    """把瀏覽器儲存結果同步回 Python 狀態。"""
    widget = solara.use_memo(lambda: _瀏覽器儲存Widget(), dependencies=[])
    stored_json = solara.use_trait_observe(widget, "stored_json")
    storage_ready = solara.use_trait_observe(widget, "storage_ready")
    storage_error = solara.use_trait_observe(widget, "error")

    def sync_saved_data() -> None:
        if not storage_ready or not stored_json:
            return
        set_saved_data(_解析瀏覽器儲存(stored_json))

    def sync_storage_error() -> None:
        if set_storage_error is not None:
            set_storage_error(storage_error)

    solara.use_effect(sync_saved_data, [storage_ready, stored_json])
    solara.use_effect(sync_storage_error, [storage_error])
    solara.use_effect(lambda: setattr(widget, "payload", payload), [payload])
    solara.display(widget)


def _計算直線距離公尺(origin_lat: float, origin_lon: float, target_lat: float, target_lon: float) -> float:
    """使用 Haversine 球面距離計算兩點的直線距離，單位為公尺。"""
    from math import asin, cos, radians, sin, sqrt

    lat1 = radians(origin_lat)
    lat2 = radians(target_lat)
    delta_lat = radians(target_lat - origin_lat)
    delta_lon = radians(target_lon - origin_lon)
    value = sin(delta_lat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(delta_lon / 2) ** 2
    return 6371000 * 2 * asin(sqrt(value))


def _點是否在屏東縣(lat: float, lon: float, towns: gpd.GeoDataFrame) -> bool:
    """以現有屏東縣鄉鎮界線判斷地圖點是否在縣界內。"""
    point = Point(lon, lat)
    return bool(towns.geometry.covers(point).any())


def _project_root() -> Path:
    """尋找包含 data/ 與 outputs/ 的專案根目錄。"""
    configured_root = os.getenv("YOUBIKE_PROJECT_ROOT")
    candidates: list[Path] = []
    if configured_root:
        candidates.append(Path(configured_root).expanduser())

    app_dir = Path(__file__).resolve().parent
    candidates.extend([app_dir, Path.cwd(), *app_dir.parents])

    for candidate in candidates:
        if (
            (candidate / "data" / "raw" / "Taiwan_boundaries" / "Town" / "Taiwan_town.shp").exists()
            and (candidate / "outputs").is_dir()
        ):
            return candidate

    return Path(configured_root).expanduser() if configured_root else app_dir


PROJECT_ROOT = _project_root()
STATION_CSV = Path(
    os.getenv(
        "YOUBIKE_STATION_CSV",
        str(PROJECT_ROOT / "outputs" / "PingtungCounty_YouBike_stations_20261103_230447.csv"),
    )
).expanduser()
TOWNSHIP_SHP = Path(
    os.getenv(
        "YOUBIKE_TOWN_SHP",
        str(PROJECT_ROOT / "data" / "Taiwan_town.shp"),
    )
).expanduser()


def _display_time(value: Any) -> str:
    """把來源時間顯示為台灣時間。"""
    if value is None or pd.isna(value):
        return "未提供"
    timestamp = pd.to_datetime(value, errors="coerce", utc=True)
    if pd.isna(timestamp):
        return str(value)
    return timestamp.tz_convert(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _assign_townships(stations: pd.DataFrame, towns: gpd.GeoDataFrame) -> pd.DataFrame:
    """用站點座標與鄉鎮界線配對，避免依賴額外的空間索引套件。"""
    result = stations.copy()
    result["鄉鎮市區"] = "未匹配"

    points: dict[Any, Point] = {}
    for index, row in result.iterrows():
        lon = row["StationPosition.PositionLon"]
        lat = row["StationPosition.PositionLat"]
        if pd.notna(lon) and pd.notna(lat):
            points[index] = Point(float(lon), float(lat))

    assigned: set[Any] = set()
    for town_name, geometry in zip(towns["TOWNNAME"], towns.geometry):
        if geometry is None or geometry.is_empty:
            continue
        for index, point in points.items():
            if index not in assigned and geometry.covers(point):
                result.at[index, "鄉鎮市區"] = str(town_name).strip()
                assigned.add(index)

    return result


def _load_static_data() -> dict[str, Any]:
    """讀取站點清冊與鄉鎮界線，建立可篩選的站點資料。"""
    if not STATION_CSV.exists():
        raise FileNotFoundError(
            f"找不到屏東站點 CSV：{STATION_CSV}。"
            "請將 app.py 放在專案根目錄，或設定 YOUBIKE_STATION_CSV。"
        )
    if not TOWNSHIP_SHP.exists():
        raise FileNotFoundError(
            f"找不到鄉鎮界線 Shapefile：{TOWNSHIP_SHP}。"
            "請保留 .shp、.shx、.dbf、.prj 等同名檔案，"
            "或設定 YOUBIKE_TOWN_SHP。"
        )

    stations = pd.read_csv(STATION_CSV, encoding="utf-8-sig", dtype={"StationUID": str, "StationID": str})
    required_station_fields = {
        "StationUID",
        "StationID",
        "BikesCapacity",
        "StationName.Zh_tw",
        "StationPosition.PositionLon",
        "StationPosition.PositionLat",
    }
    missing_station_fields = required_station_fields.difference(stations.columns)
    if missing_station_fields:
        raise ValueError(f"站點 CSV 缺少必要欄位：{', '.join(sorted(missing_station_fields))}")

    for column in ("StationPosition.PositionLon", "StationPosition.PositionLat", "BikesCapacity"):
        stations[column] = pd.to_numeric(stations[column], errors="coerce")
    stations["StationUID"] = stations["StationUID"].astype(str).str.strip()
    stations["StationID"] = stations["StationID"].astype(str).str.strip()

    all_towns = gpd.read_file(TOWNSHIP_SHP, encoding="utf-8")

    required_boundary_fields = {"COUNTYNAME", "TOWNNAME", "geometry"}
    missing_boundary_fields = required_boundary_fields.difference(all_towns.columns)
    if missing_boundary_fields:
        raise ValueError(
            f"鄉鎮界線缺少必要欄位：{', '.join(sorted(missing_boundary_fields))}"
        )
    if all_towns.crs is None:
        raise ValueError("鄉鎮界線沒有座標系統資訊，請確認同目錄的 .prj 檔案存在。")

    county_names = all_towns["COUNTYNAME"].astype(str).str.strip()
    pingtung = all_towns.loc[
        county_names.str.contains("屏東", regex=False),
        ["COUNTYNAME", "TOWNNAME", "geometry"],
    ].copy()
    if pingtung.empty:
        raise ValueError("鄉鎮界線中找不到屏東縣，請確認圖層編碼及欄位內容。")

    pingtung = pingtung.to_crs("EPSG:4326").reset_index(drop=True)
    catalog_time = None
    snapshot_time_field = "快照時間（台北）"
    if snapshot_time_field in stations.columns and not stations.empty:
        catalog_time = stations[snapshot_time_field].dropna().iloc[0] if stations[snapshot_time_field].notna().any() else None

    return {
        "stations": stations,
        "towns": pingtung,
        "catalog_time": catalog_time,
    }


def _load_static_data_safe() -> dict[str, Any]:
    """將讀檔錯誤轉成頁面可顯示的訊息。"""
    try:
        return {"data": _load_static_data(), "error": None}
    except Exception as error:
        return {"data": None, "error": str(error)}


def _prepare_current_stations(
    current: pd.DataFrame,
    catalog: pd.DataFrame,
    towns: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """把老師資料層欄位轉成期中 App 使用的欄位，再以新座標配對鄉鎮。"""
    required_fields = {
        "StationUID",
        "站名",
        "經度",
        "緯度",
        "車柱數",
        "可借車",
        "可還空位",
        "ServiceStatus",
        "狀態",
    }
    missing_fields = required_fields.difference(current.columns)
    if missing_fields:
        raise ValueError(f"TDX 資料層缺少必要欄位：{', '.join(sorted(missing_fields))}")

    # 新資料層的「可借車」就是舊程式的 AvailableRentBikes；
    # 「可還空位」則對應 AvailableReturnBikes。
    stations = current.rename(
        columns={
            "站名": "StationName.Zh_tw",
            "經度": "StationPosition.PositionLon",
            "緯度": "StationPosition.PositionLat",
            "車柱數": "BikesCapacity",
            "可借車": "AvailableRentBikes",
            "可還空位": "AvailableReturnBikes",
        }
    ).copy()
    catalog_ids = catalog[["StationUID", "StationID"]].drop_duplicates("StationUID")
    stations = stations.merge(catalog_ids, on="StationUID", how="left")
    stations["鄉鎮市區"] = _assign_townships(stations, towns)["鄉鎮市區"]
    return stations


def _map_feature_collection(stations: pd.DataFrame) -> dict[str, Any]:
    """建立 Leaflet 可使用的 GeoJSON 點圖層。"""
    features = []
    for _, row in stations.iterrows():
        lon = row["StationPosition.PositionLon"]
        lat = row["StationPosition.PositionLat"]
        if pd.isna(lon) or pd.isna(lat):
            continue

        station_uid = str(row["StationUID"])
        station_name = str(row["StationName.Zh_tw"])
        available = row.get("AvailableRentBikes")
        returns = row.get("AvailableReturnBikes")
        if pd.isna(available):
            available = None
        else:
            available = int(available)
        if pd.isna(returns):
            returns = None
        else:
            returns = int(returns)
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [float(lon), float(lat)],
                },
                "properties": {
                    "StationUID": station_uid,
                    "StationName": station_name,
                    "AvailableRentBikes": available,
                    "AvailableReturnBikes": returns,
                    "狀態": row["狀態"],
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _build_map(
    stations: pd.DataFrame,
    towns: gpd.GeoDataFrame,
    selected_town: str,
    set_selected_station: Any,
) -> leafmap.Map:
    """建立 Leafmap 地圖、鄉鎮界線與可點選站點。"""
    if selected_town == ALL_TOWNS:
        min_lon, min_lat, max_lon, max_lat = towns.total_bounds
        center = ((min_lat + max_lat) / 2, (min_lon + max_lon) / 2)
        zoom = 9
    else:
        selected_geometry = towns.loc[towns["TOWNNAME"].astype(str).str.strip() == selected_town]
        if selected_geometry.empty:
            min_lon, min_lat, max_lon, max_lat = towns.total_bounds
            center = ((min_lat + max_lat) / 2, (min_lon + max_lon) / 2)
            zoom = 9
        else:
            point = selected_geometry.geometry.iloc[0].representative_point()
            center = (point.y, point.x)
            zoom = 12

    map_widget = leafmap.Map(
        center=center,
        zoom=zoom,
        scroll_wheel_zoom=True,
        tap=True,
    )
    map_widget.remove_layer(map_widget.layers[0])
    map_widget.layout.width = "100%"
    map_widget.layout.height = "500px"
    map_widget.add_layer(
        TileLayer(
            url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
            attribution='© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> 貢獻者',
            name="OpenStreetMap",
        )
    )

    boundary_data = json.loads(towns.to_json())

    def town_style(feature: dict[str, Any]) -> dict[str, Any]:
        name = str(feature.get("properties", {}).get("TOWNNAME", "")).strip()
        selected = selected_town == ALL_TOWNS or name == selected_town
        return {
            "color": "#0f766e" if selected else "#64748b",
            "weight": 3 if name == selected_town else 1,
            "fillColor": "#14b8a6" if name == selected_town else "#94a3b8",
            "fillOpacity": 0.18 if name == selected_town else 0.04,
        }

    map_widget.add_layer(
        GeoJSON(
            data=boundary_data,
            name="屏東縣鄉鎮市區界線",
            style_callback=town_style,
            hover_style={"color": "#f97316", "weight": 3, "fillOpacity": 0.25},
        )
    )

    def station_style(feature: dict[str, Any]) -> dict[str, Any]:
        status = feature.get("properties", {}).get("狀態")
        styles = {
            "空車": {
                "radius": 7,
                "color": "#000000",
                "weight": 1,
                "fillColor": "#D55E00",
                "fillOpacity": 0.95,
            },
            "滿站": {
                "radius": 7,
                "color": "#0072B2",
                "weight": 3,
                "fillColor": "#FFFFFF",
                "fillOpacity": 0.7,
            },
            "暫停營運": {
                "radius": 6,
                "color": "#000000",
                "weight": 1.5,
                "dashArray": "2 3",
                "fillOpacity": 0,
            },
            "正常": {
                "radius": 4,
                "color": "#777777",
                "weight": 1,
                "fillColor": "#CCCCCC",
                "fillOpacity": 0.8,
            },
        }
        return styles.get(status, styles["正常"])

    station_layer = GeoJSON(
        data=_map_feature_collection(stations),
        name=MAP_STATION_LAYER,
        point_style={"radius": 7},
        style_callback=station_style,
    )

    def handle_station_click(event: dict[str, Any], feature: dict[str, Any]) -> None:
        station_uid = feature.get("properties", {}).get("StationUID")
        if station_uid:
            set_selected_station(str(station_uid))

    station_layer.on_click(handle_station_click)
    map_widget.add_layer(station_layer)
    map_widget.add_control(ScaleControl(position="bottomleft"))
    map_widget.add_control(FullScreenControl(position="topleft"))
    map_widget.add_layer_control()
    return map_widget


def _update_map_station_data(map_widget: leafmap.Map, stations: pd.DataFrame) -> None:
    """更新既有站點圖層，不重建地圖，保留使用者的縮放與位置。"""
    for layer in map_widget.layers:
        if getattr(layer, "name", None) == MAP_STATION_LAYER:
            layer.data = _map_feature_collection(stations)
            return
    raise ValueError(f"地圖中找不到站點圖層：{MAP_STATION_LAYER}")


def _build_map_safe(
    stations: pd.DataFrame,
    towns: gpd.GeoDataFrame,
    selected_town: str,
    set_selected_station: Any,
) -> dict[str, Any]:
    """將建圖錯誤轉成頁面可顯示的訊息。"""
    try:
        return {
            "map": _build_map(stations, towns, selected_town, set_selected_station),
            "error": None,
        }
    except Exception as error:
        return {"map": None, "error": str(error)}


def _build_topic_map(
    stations: pd.DataFrame,
    towns: gpd.GeoDataFrame,
    origin: dict[str, Any] | None,
    destination: dict[str, Any] | None,
    origin_radius: int,
    destination_radius: int,
    set_map_click: Any,
    custom_station_names: dict[str, str] | None = None,
) -> leafmap.Map:
    """建立專題地圖：縣界、站點、出發地、目的地及直線搜尋範圍。"""
    min_lon, min_lat, max_lon, max_lat = towns.total_bounds
    center = ((min_lat + max_lat) / 2, (min_lon + max_lon) / 2)
    map_widget = leafmap.Map(center=center, zoom=9, scroll_wheel_zoom=True, tap=True)
    map_widget.remove_layer(map_widget.layers[0])
    map_widget.layout.width = "100%"
    map_widget.layout.height = "520px"
    map_widget.add_layer(
        TileLayer(
            url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
            attribution='© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> 貢獻者',
            name="OpenStreetMap",
        )
    )

    boundary_data = json.loads(towns.to_json())

    def boundary_style(feature: dict[str, Any]) -> dict[str, Any]:
        return {
            "color": "#0f766e",
            "weight": 1,
            "fillColor": "#14b8a6",
            "fillOpacity": 0.05,
        }

    map_widget.add_layer(
        GeoJSON(
            data=boundary_data,
            name="屏東縣鄉鎮市區界線",
            style_callback=boundary_style,
        )
    )
    map_stations = stations.copy()
    if custom_station_names:
        map_stations["StationName.Zh_tw"] = map_stations.apply(
            lambda row: custom_station_names.get(
                str(row["StationUID"]),
                str(row["StationName.Zh_tw"]),
            ),
            axis=1,
        )

    map_widget.add_layer(
        GeoJSON(
            data=_map_feature_collection(map_stations),
            name=MAP_STATION_LAYER,
            point_style={"radius": 7},
            style_callback=lambda feature: {
                "radius": 6,
                "color": "#263238",
                "weight": 1,
                "fillColor": "#1976d2",
                "fillOpacity": 0.85,
            },
        )
    )

    if origin:
        lat = float(origin["lat"])
        lon = float(origin["lon"])
        map_widget.add_layer(
            Circle(
                location=(lat, lon),
                radius=origin_radius,
                color="#D55E00",
                fill_color="#D55E00",
                fill_opacity=0.10,
                weight=3,
                name="出發地搜尋範圍",
            )
        )
        map_widget.add_layer(
            Marker(location=(lat, lon), title=f"出發地：{origin['name']}", draggable=False)
        )

    if destination:
        lat = float(destination["lat"])
        lon = float(destination["lon"])
        map_widget.add_layer(
            Circle(
                location=(lat, lon),
                radius=destination_radius,
                color="#0072B2",
                fill_color="#0072B2",
                fill_opacity=0.10,
                weight=3,
                name="目的地搜尋範圍",
            )
        )
        map_widget.add_layer(
            Marker(location=(lat, lon), title=f"目的地：{destination['name']}", draggable=False)
        )

    def handle_map_interaction(**content: Any) -> None:
        """只處理明確的地圖點選事件，忽略縮放、拖曳與滑鼠移動。"""
        interaction_type = content.get("type", content.get("event"))
        if interaction_type not in ("click", "mouseclick"):
            return

        lat = content.get("lat", content.get("latitude"))
        lon = content.get("lon", content.get("lng", content.get("longitude")))

        candidates: list[tuple[float, float]] = []
        if lat is not None and lon is not None:
            try:
                lat_value = float(lat)
                lon_value = float(lon)
                candidates.extend([
                    (lat_value, lon_value),
                    (lon_value, lat_value),
                ])
            except (TypeError, ValueError):
                pass

        coordinates = content.get("coordinates")
        if isinstance(coordinates, (list, tuple)) and len(coordinates) >= 2:
            try:
                first = float(coordinates[0])
                second = float(coordinates[1])
                candidates.extend([
                    (second, first),
                    (first, second),
                ])
            except (TypeError, ValueError):
                pass

        for candidate_lat, candidate_lon in candidates:
            if _點是否在屏東縣(candidate_lat, candidate_lon, towns):
                set_map_click({"lat": candidate_lat, "lon": candidate_lon})
                break

    map_widget.on_interaction(handle_map_interaction)
    map_widget.add_control(ScaleControl(position="bottomleft"))
    map_widget.add_control(FullScreenControl(position="topleft"))
    map_widget.add_layer_control()
    return map_widget


def _搜尋附近站點(
    stations: pd.DataFrame,
    location: dict[str, Any],
    radius: int,
) -> pd.DataFrame:
    """依 Haversine 距離篩選站點並由近到遠排序。"""
    result = stations.copy()
    result["直線距離公尺"] = result.apply(
        lambda row: _計算直線距離公尺(
            float(location["lat"]),
            float(location["lon"]),
            float(row["StationPosition.PositionLat"]),
            float(row["StationPosition.PositionLon"]),
        )
        if pd.notna(row["StationPosition.PositionLat"])
        and pd.notna(row["StationPosition.PositionLon"])
        else None,
        axis=1,
    )
    result = result[result["直線距離公尺"].notna()].copy()
    result = result[result["直線距離公尺"] <= radius].copy()
    return result.sort_values("直線距離公尺", ascending=True, na_position="last").reset_index(drop=True)


def _availability_text(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{int(value):,}"


def _show_station_legend() -> None:
    """用文字、顏色與圓點樣式說明站點狀態。"""
    items = [
        ("空車", 13, "#D55E00", "#000000", "solid"),
        ("滿站", 13, "#FFFFFF", "#0072B2", "solid"),
        ("暫停營運", 11, "transparent", "#000000", "dashed"),
        ("正常", 8, "#CCCCCC", "#777777", "solid"),
    ]
    with solara.Div(
        style={
            "display": "flex",
            "flex-wrap": "wrap",
            "align-items": "center",
            "gap": "8px 16px",
        }
    ):
        for label, size, fill_color, border_color, border_style in items:
            with solara.Div(
                style={
                    "display": "inline-flex",
                    "align-items": "center",
                    "gap": "6px",
                }
            ):
                solara.Div(
                    style={
                        "width": f"{size}px",
                        "height": f"{size}px",
                        "flex": "0 0 auto",
                        "box-sizing": "border-box",
                        "border-radius": "50%",
                        "border": f"2px {border_style} {border_color}",
                        "background-color": fill_color,
                    }
                )
                solara.Div(label, style={"font-size": "14px"})


def use_定時檢查(seconds: int) -> int:
    """頁面開啟時定時重讀全站快取；頁面結束後計時工作也會取消。"""
    refresh_count, set_refresh_count = solara.use_state(0)

    def update_page(cancel: threading.Event) -> None:
        while not cancel.wait(seconds):
            set_refresh_count(lambda count: count + 1)

    solara.use_thread(update_page, dependencies=[])
    return refresh_count


def _站點記錄可序列化(stations: pd.DataFrame) -> list[dict[str, Any]]:
    """把站點表轉成瀏覽器快照可保存的純資料。"""
    records = []
    for _, row in stations.iterrows():
        record = {}
        for column, value in row.items():
            if pd.isna(value):
                record[column] = None
            elif hasattr(value, "item"):
                record[column] = value.item()
            elif hasattr(value, "isoformat"):
                record[column] = value.isoformat()
            else:
                record[column] = str(value)
        records.append(record)
    return records


def _顯示搜尋結果(
    title: str,
    table: pd.DataFrame,
    is_origin: bool,
    custom_station_names: dict[str, str],
    set_custom_station_name: Any,
    restore_station_name: Any,
    favorite_station_uids: list[str],
    toggle_favorite_station: Any,
) -> None:
    """顯示單一地點的直線距離站點結果。"""
    with solara.Card(title):
        solara.Markdown("依距離由近到遠排列")
        if table.empty:
            solara.Warning("此範圍內沒有 YouBike 站；請調大半徑後重新搜尋。")
            return
        rows = table.copy()
        rows["距離"] = rows["直線距離公尺"].map(
            lambda value: f"{int(round(float(value))):,} 公尺"
        )
        rows["站名"] = rows.apply(
            lambda row: custom_station_names.get(
                str(row["StationUID"]),
                str(row["StationName.Zh_tw"]),
            ),
            axis=1,
        )
        rows["可借車數"] = pd.to_numeric(rows["AvailableRentBikes"], errors="coerce")
        rows["可還車位"] = pd.to_numeric(rows["AvailableReturnBikes"], errors="coerce")
        rows["資料更新時間"] = rows["UpdateTime"].map(_display_time) if "UpdateTime" in rows else "未提供"

        for _, row in rows.iterrows():
            station_uid = str(row["StationUID"])
            original_name = str(row["StationName.Zh_tw"])
            current_name = str(row["站名"])
            with solara.Card(current_name):
                solara.Markdown(
                    f"- 距離：{row['距離']}（直線距離）\n"
                    f"- 可借車數：**{_availability_text(row['可借車數']) if is_origin else _availability_text(row['可借車數'])}**\n"
                    f"- 可還車位："
                    f"{'**' + _availability_text(row['可還車位']) + '**' if not is_origin else _availability_text(row['可還車位'])}\n"
                    f"- 資料更新時間：{row['資料更新時間']}"
                )
                solara.InputText(
                    label="自訂站名",
                    value=current_name,
                    on_value=lambda name, uid=station_uid: set_custom_station_name(uid, name),
                    continuous_update=True,
                )
                solara.Markdown(f"原始 TDX 站名：{original_name}")
                solara.Button(
                    "恢復原名",
                    on_click=lambda uid=station_uid: restore_station_name(uid),
                    disabled=station_uid not in custom_station_names,
                )
                solara.Button(
                    "移除最愛" if station_uid in favorite_station_uids else "加入最愛",
                    color="primary",
                    on_click=lambda uid=station_uid: toggle_favorite_station(uid),
                )


@solara.component
def _專題搜尋頁(
    stations: pd.DataFrame,
    towns: gpd.GeoDataFrame,
    allow_save: bool,
    source_title: str,
    tdx_data_time: Any = None,
    tdx_error: str | None = None,
):
    """處理地點管理、半徑搜尋、地圖與即時／瀏覽器快照結果。"""
    saved_data, set_saved_data = solara.use_state({"places": [], "snapshots": [], "favorite_station_uids": []})
    places, set_places = solara.use_state(saved_data["places"])
    snapshots, set_snapshots = solara.use_state(saved_data["snapshots"])
    custom_station_names, set_custom_station_names = solara.use_state(
        saved_data.get("custom_station_names", {})
    )
    favorite_station_uids, set_favorite_station_uids = solara.use_state(
        saved_data.get("favorite_station_uids", [])
    )
    pending_click, set_pending_click = solara.use_state(None)
    pending_name, set_pending_name = solara.use_state("")
    pending_type, set_pending_type = solara.use_state("住家")
    input_lat, set_input_lat = solara.use_state("")
    input_lon, set_input_lon = solara.use_state("")
    coordinate_error, set_coordinate_error = solara.use_state("")
    origin_id, set_origin_id = solara.use_state("")
    destination_id, set_destination_id = solara.use_state("")
    origin_radius, set_origin_radius = solara.use_state(500)
    destination_radius, set_destination_radius = solara.use_state(500)
    applied_search, set_applied_search = solara.use_state(None)
    storage_error, set_storage_error = solara.use_state("")
    storage_payload, set_storage_payload = solara.use_state(
        {"action": "load", "key": 瀏覽器儲存鍵}
    )

    def merge_saved_data(data: dict[str, Any]) -> None:
        set_saved_data(data)
        set_places(data.get("places", []))
        set_snapshots(data.get("snapshots", []))
        set_custom_station_names(data.get("custom_station_names", {}))
        set_favorite_station_uids(data.get("favorite_station_uids", []))

    def save_all(
        next_places: list[dict[str, Any]],
        next_snapshots: list[dict[str, Any]],
        next_custom_station_names: dict[str, str] | None = None,
        next_favorite_station_uids: list[str] | None = None,
    ) -> None:
        data = {
            "places": next_places,
            "snapshots": next_snapshots,
            "custom_station_names": (
                custom_station_names
                if next_custom_station_names is None
                else next_custom_station_names
            ),
            "favorite_station_uids": (
                favorite_station_uids
                if next_favorite_station_uids is None
                else next_favorite_station_uids
            ),
        }
        set_saved_data(data)
        set_storage_payload(
            {"action": "save", "key": 瀏覽器儲存鍵, "data": data}
        )

    def apply_coordinates() -> None:
        """驗證經緯度格式、座標範圍及屏東縣界線。"""
        try:
            lat = float(input_lat.strip())
            lon = float(input_lon.strip())
        except (AttributeError, ValueError):
            set_coordinate_error("請輸入有效的數字經緯度。")
            set_pending_click(None)
            return

        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            set_coordinate_error("緯度需介於 -90 至 90，經度需介於 -180 至 180。")
            set_pending_click(None)
            return

        set_coordinate_error("")
        select_pending_location({"lat": lat, "lon": lon})

    def select_pending_location(location: dict[str, Any]) -> None:
        """地圖點選或經緯度套用後統一更新待新增地點與輸入欄位。"""
        lat = float(location["lat"])
        lon = float(location["lon"])
        set_pending_click(location)
        set_input_lat(f"{lat:.6f}")
        set_input_lon(f"{lon:.6f}")
        set_coordinate_error("")

    def add_place() -> None:
        if not pending_click:
            return
        if not pending_name.strip():
            return
        if not _點是否在屏東縣(pending_click["lat"], pending_click["lon"], towns):
            return
        place = {
            "id": f"{pending_click['lat']:.6f},{pending_click['lon']:.6f},{len(places)}",
            "name": pending_name.strip(),
            "type": pending_type,
            "lat": pending_click["lat"],
            "lon": pending_click["lon"],
        }
        next_places = places + [place]
        set_places(next_places)
        save_all(next_places, snapshots)
        set_pending_name("")
        set_pending_click(None)
        set_input_lat("")
        set_input_lon("")
        set_coordinate_error("")

    def rename_place(place_id: str, name: str) -> None:
        next_places = [
            {**place, "name": name} if place["id"] == place_id else place
            for place in places
        ]
        set_places(next_places)
        save_all(next_places, snapshots)

    def delete_place(place_id: str) -> None:
        next_places = [place for place in places if place["id"] != place_id]
        set_places(next_places)
        if origin_id == place_id:
            set_origin_id("")
        if destination_id == place_id:
            set_destination_id("")
        save_all(next_places, snapshots)

    def set_custom_station_name(station_uid: str, name: str) -> None:
        """保存站點卡片中的自訂站名；空白時不覆寫原始站名。"""
        custom_name = name.strip()
        if not custom_name:
            return
        next_names = {**custom_station_names, station_uid: custom_name}
        set_custom_station_names(next_names)
        save_all(places, snapshots, next_names)

    def restore_station_name(station_uid: str) -> None:
        """刪除單一站點的自訂站名，重新顯示 TDX 原始站名。"""
        next_names = dict(custom_station_names)
        next_names.pop(station_uid, None)
        set_custom_station_names(next_names)
        save_all(places, snapshots, next_names)

    def toggle_favorite_station(station_uid: str) -> None:
        if station_uid in favorite_station_uids:
            next_favorite_station_uids = [uid for uid in favorite_station_uids if uid != station_uid]
        else:
            next_favorite_station_uids = favorite_station_uids + [station_uid]
        set_favorite_station_uids(next_favorite_station_uids)
        save_all(places, snapshots, next_favorite_station_uids=next_favorite_station_uids)

    def run_search() -> None:
        """把目前選擇的出發地、目的地與半徑套用到地圖和結果。"""
        if not origin_id or not destination_id:
            set_applied_search(None)
            return
        set_applied_search(
            {
                "origin_id": origin_id,
                "destination_id": destination_id,
                "origin_radius": origin_radius,
                "destination_radius": destination_radius,
            }
        )

    origin = next((place for place in places if place["id"] == origin_id), None)
    destination = next((place for place in places if place["id"] == destination_id), None)
    is_outside = bool(
        pending_click
        and not _點是否在屏東縣(pending_click["lat"], pending_click["lon"], towns)
    )
    applied_origin = None
    applied_destination = None
    applied_origin_radius = 500
    applied_destination_radius = 500
    if applied_search:
        applied_origin = next(
            (place for place in places if place["id"] == applied_search["origin_id"]),
            None,
        )
        applied_destination = next(
            (place for place in places if place["id"] == applied_search["destination_id"]),
            None,
        )
        applied_origin_radius = applied_search.get("origin_radius", 500)
        applied_destination_radius = applied_search.get("destination_radius", 500)

    solara.Title("屏東縣 YouBike 出發與目的地查詢")
    with solara.Column(gap="12px", classes=["mobile-app"]):
        solara.Markdown(
            "# 屏東縣 YouBike 出發與目的地查詢\n"
            "地圖點選可新增地點；搜尋範圍是直線距離，不代表導航路線。"
        )
        solara.Markdown(
            f"**資料來源**：運輸資料流通服務平臺（TDX）屏東縣 YouBike 站點與即時車位  \n"
            f"{source_title}"
        )
        _瀏覽器儲存(storage_payload, merge_saved_data, set_storage_error)
        if storage_error:
            solara.Warning(storage_error)

        with solara.ColumnsResponsive(12, medium=6):
            solara.Select(
                label="出發地",
                values=[""] + [place["name"] for place in places],
                value=origin["name"] if origin else "",
                on_value=lambda name: set_origin_id(
                    next((place["id"] for place in places if place["name"] == name), "")
                ),
            )
            solara.Select(
                label="目的地",
                values=[""] + [place["name"] for place in places],
                value=destination["name"] if destination else "",
                on_value=lambda name: set_destination_id(
                    next((place["id"] for place in places if place["name"] == name), "")
                ),
            )
            solara.Select(
                label="出發地搜尋半徑（公尺）",
                values=搜尋半徑選項,
                value=origin_radius,
                on_value=set_origin_radius,
            )
            solara.Select(
                label="目的地搜尋半徑（公尺）",
                values=搜尋半徑選項,
                value=destination_radius,
                on_value=set_destination_radius,
            )
            solara.Button(
                "搜尋",
                color="primary",
                on_click=run_search,
                disabled=not origin_id or not destination_id,
            )

        map_response = solara.use_memo(
            lambda: _build_topic_map(
                stations,
                towns,
                applied_origin,
                applied_destination,
                applied_origin_radius,
                applied_destination_radius,
                select_pending_location,
                custom_station_names,
            ),
            dependencies=[
                applied_search["origin_id"] if applied_search else "",
                applied_search["destination_id"] if applied_search else "",
                applied_search.get("origin_radius", 500) if applied_search else 500,
                applied_search.get("destination_radius", 500) if applied_search else 500,
                len(stations),
                json.dumps(custom_station_names, ensure_ascii=False),
            ],
        )
        with solara.Card("屏東縣地圖"):
            solara.display(map_response)
            solara.Markdown(
                "橘色圓形為出發地直線搜尋範圍，藍色圓形為目的地直線搜尋範圍。"
            )

        if applied_origin and applied_destination:
            solara.Info(
                f"已套用搜尋半徑：出發地 {applied_origin_radius:,} 公尺、"
                f"目的地 {applied_destination_radius:,} 公尺（直線距離）"
            )
            origin_results = _搜尋附近站點(stations, applied_origin, applied_origin_radius)
            destination_results = _搜尋附近站點(stations, applied_destination, applied_destination_radius)
            with solara.ColumnsResponsive(12, medium=6):
                _顯示搜尋結果(
                    "出發地附近站點",
                    origin_results,
                    True,
                    custom_station_names,
                    set_custom_station_name,
                    restore_station_name,
                    favorite_station_uids,
                    toggle_favorite_station,
                )
                _顯示搜尋結果(
                    "目的地附近站點",
                    destination_results,
                    False,
                    custom_station_names,
                    set_custom_station_name,
                    restore_station_name,
                    favorite_station_uids,
                    toggle_favorite_station,
                )
        else:
            solara.Info("請選擇出發地與目的地後搜尋。")

        with solara.Card("我的最愛站點"):
            if not favorite_station_uids:
                solara.Info("尚未收藏站點；可在搜尋結果的站點卡片點「加入最愛」。")
            else:
                favorite_rows = stations[
                    stations["StationUID"].astype(str).isin(favorite_station_uids)
                ].copy()
                if favorite_rows.empty:
                    solara.Warning("目前沒有可顯示的收藏站點最新資料。")
                for _, row in favorite_rows.iterrows():
                    station_uid = str(row["StationUID"])
                    original_name = str(row["StationName.Zh_tw"])
                    current_name = custom_station_names.get(station_uid, original_name)
                    with solara.Card(current_name):
                        solara.Markdown(
                            f"- 可借車數：**{_availability_text(row['AvailableRentBikes'])}**\n"
                            f"- 可還車位：{_availability_text(row['AvailableReturnBikes'])}\n"
                            f"- 資料更新時間：{_display_time(row.get('UpdateTime'))}"
                        )
                        solara.InputText(
                            label="自訂站名",
                            value=current_name,
                            on_value=lambda name, uid=station_uid: set_custom_station_name(uid, name),
                            continuous_update=True,
                        )
                        solara.Markdown(f"原始 TDX 站名：{original_name}")
                        solara.Button(
                            "移除最愛",
                            color="error",
                            on_click=lambda uid=station_uid: toggle_favorite_station(uid),
                        )

        if allow_save:
            def save_snapshot() -> None:
                snapshot = {
                    "id": datetime.now(TAIPEI_TZ).isoformat(),
                    "saved_at": datetime.now(TAIPEI_TZ).isoformat(),
                    "tdx_update_time": tdx_data_time,
                    "stations": _站點記錄可序列化(stations),
                }
                next_snapshots = [snapshot] + snapshots
                set_snapshots(next_snapshots)
                save_all(places, next_snapshots)

            solara.Button(
                "保存目前車況",
                color="primary",
                on_click=save_snapshot,
            )

        with solara.Card("新增地點"):
            solara.Markdown(
                "可在地圖點選位置，也可輸入緯度與經度；新增前必須位於屏東縣。"
            )
            if pending_click:
                solara.Info(
                    f"已選位置：緯度 {pending_click['lat']:.6f}、經度 {pending_click['lon']:.6f}"
                )
            if coordinate_error:
                solara.Warning(coordinate_error)
            if is_outside:
                solara.Warning("目前只支援屏東縣")

            with solara.ColumnsResponsive(12, medium=6):
                solara.InputText(
                    label="緯度（例如 22.6820）",
                    value=input_lat,
                    on_value=set_input_lat,
                    continuous_update=True,
                )
                solara.InputText(
                    label="經度（例如 120.4881）",
                    value=input_lon,
                    on_value=set_input_lon,
                    continuous_update=True,
                )
            solara.Button(
                "套用經緯度",
                color="primary",
                on_click=apply_coordinates,
                disabled=not input_lat.strip() or not input_lon.strip(),
            )

            with solara.ColumnsResponsive(12, medium=6):
                solara.InputText(
                    label="地點名稱",
                    value=pending_name,
                    on_value=set_pending_name,
                )
                solara.Select(
                    label="地點類型",
                    values=地點類型選項,
                    value=pending_type,
                    on_value=set_pending_type,
                )
            solara.Button(
                "新增地點",
                color="primary",
                on_click=add_place,
                disabled=not pending_click or not pending_name.strip() or is_outside,
            )

        if places:
            solara.Markdown("### 已保存地點")
            for place in places:
                with solara.Card(place["name"]):
                    solara.InputText(
                        label="地點名稱",
                        value=place["name"],
                        on_value=lambda name, place_id=place["id"]: rename_place(place_id, name),
                    )
                    solara.Markdown(
                        f"類型：{place['type']}；緯度：{place['lat']:.6f}；經度：{place['lon']:.6f}"
                    )
                    solara.Button(
                        "刪除",
                        color="error",
                        on_click=lambda place_id=place["id"]: delete_place(place_id),
                    )


@solara.component
def _專題即時頁():
    """屏東縣 YouBike 專題即時查詢頁。"""
    refresh_count = use_定時檢查(60)
    static_response = solara.use_memo(_load_static_data_safe, dependencies=[])
    tdx_result = solara.use_memo(
        lambda: tdx.取得即時資料(COUNTY_CODE),
        dependencies=[refresh_count],
    )
    if static_response["error"]:
        solara.Error(f"讀取站點或鄉鎮界線失敗：{static_response['error']}")
        return
    static_result = static_response["data"]
    stations = _prepare_current_stations(
        tdx_result["表"],
        static_result["stations"],
        static_result["towns"],
    )
    _show_data_freshness(tdx_result)
    source_title = (
        f"**TDX UpdateTime**：{_display_time(tdx_result['資料時間'])}  \n"
        f"**本次取得時間**：{_display_time(tdx_result['抓取時間'])}"
    )
    _專題搜尋頁(
        stations=stations,
        towns=static_result["towns"],
        allow_save=True,
        source_title=source_title,
        tdx_data_time=tdx_result["資料時間"],
        tdx_error=tdx_result["錯誤"],
    )


@solara.component
def _瀏覽器快照頁():
    """只讀瀏覽器保存的快照或 repo 隨附快照，不呼叫 TDX，也不自動輪詢。"""
    static_response = solara.use_memo(_load_static_data_safe, dependencies=[])
    saved_data, set_saved_data = solara.use_state({"places": [], "snapshots": []})
    snapshots, set_snapshots = solara.use_state(saved_data["snapshots"])
    selected_id, set_selected_id = solara.use_state("static")
    storage_payload, set_storage_payload = solara.use_state(
        {"action": "load", "key": 瀏覽器儲存鍵}
    )

    def merge_saved_data(data: dict[str, Any]) -> None:
        set_saved_data(
            {
                "places": data.get("places", []),
                "snapshots": data.get("snapshots", []),
                "custom_station_names": data.get("custom_station_names", {}),
            }
        )
        set_snapshots(data.get("snapshots", []))

    solara.Markdown(
        "# 瀏覽器快照模式\n"
        "此頁不呼叫 TDX、不自動輪詢；快照仍可重新選擇出發地、目的地與直線搜尋半徑。"
    )
    _瀏覽器儲存(storage_payload, merge_saved_data)

    if static_response["error"]:
        solara.Error(f"讀取站點或鄉鎮界線失敗：{static_response['error']}")
        return
    static_result = static_response["data"]

    options = ["static"] + [snapshot["id"] for snapshot in snapshots]
    if selected_id not in options:
        set_selected_id("static")

    def clear_all() -> None:
        data = {
            "places": saved_data.get("places", []),
            "snapshots": [],
            "custom_station_names": saved_data.get("custom_station_names", {}),
            "favorite_station_uids": saved_data.get("favorite_station_uids", []),
        }
        set_saved_data(data)
        set_snapshots([])
        set_selected_id("static")
        set_storage_payload(
            {"action": "save", "key": 瀏覽器儲存鍵, "data": data}
        )

    def delete_snapshot(snapshot_id: str) -> None:
        next_snapshots = [
            snapshot for snapshot in snapshots if snapshot["id"] != snapshot_id
        ]
        data = {
            "places": saved_data.get("places", []),
            "snapshots": next_snapshots,
            "custom_station_names": saved_data.get("custom_station_names", {}),
            "favorite_station_uids": saved_data.get("favorite_station_uids", []),
        }
        set_saved_data(data)
        set_snapshots(next_snapshots)
        set_selected_id("static")
        set_storage_payload(
            {"action": "save", "key": 瀏覽器儲存鍵, "data": data}
        )

    static_label = "隨附開發快照（repo data/snapshot，非手動保存快照）"
    snapshot_labels = [
        f"{_display_time(snapshot['saved_at'])}（手動保存）"
        for snapshot in snapshots
    ]
    label_to_id = {static_label: "static"}
    label_to_id.update({
        f"{_display_time(snapshot['saved_at'])}（手動保存）": snapshot["id"]
        for snapshot in snapshots
    })
    select_options = [static_label] + snapshot_labels
    selected_label = static_label
    if selected_id != "static":
        selected_snapshot = next(
            (snapshot for snapshot in snapshots if snapshot["id"] == selected_id),
            None,
        )
        if selected_snapshot:
            selected_label = (
                f"{_display_time(selected_snapshot['saved_at'])}（手動保存）"
            )
    solara.Select(
        label="快照時間",
        values=select_options,
        value=selected_label,
        on_value=lambda label: set_selected_id(label_to_id.get(label, "static")),
    )

    if snapshots:
        solara.Button("清空全部快照", color="error", on_click=clear_all)
        for snapshot in snapshots:
            with solara.Card(_display_time(snapshot["saved_at"])):
                solara.Markdown(
                    f"實際保存時間：{_display_time(snapshot['saved_at'])}  \n"
                    f"當時 TDX UpdateTime：{_display_time(snapshot.get('tdx_update_time'))}"
                )
                solara.Button(
                    "刪除單筆",
                    color="error",
                    on_click=lambda snapshot_id=snapshot["id"]: delete_snapshot(snapshot_id),
                )

    if selected_id == "static":
        static_tdx = tdx.取得隨附快照資料(COUNTY_CODE)
        stations = _prepare_current_stations(
            static_tdx["表"],
            static_result["stations"],
            static_result["towns"],
        )
        source_title = (
            f"隨附開發快照；TDX UpdateTime：{_display_time(static_tdx['資料時間'])}"
        )
    else:
        snapshot = next(
            (item for item in snapshots if item["id"] == selected_id),
            None,
        )
        if snapshot is None:
            solara.Info("找不到選擇的快照。")
            return
        stations = pd.DataFrame(snapshot["stations"])
        if "StationPosition.PositionLat" in stations:
            stations["StationPosition.PositionLat"] = pd.to_numeric(
                stations["StationPosition.PositionLat"], errors="coerce"
            )
        if "StationPosition.PositionLon" in stations:
            stations["StationPosition.PositionLon"] = pd.to_numeric(
                stations["StationPosition.PositionLon"], errors="coerce"
            )
        source_title = (
            f"瀏覽器手動快照；實際保存時間：{_display_time(snapshot['saved_at'])}  \n"
            f"當時 TDX UpdateTime：{_display_time(snapshot.get('tdx_update_time'))}"
        )

    _專題搜尋頁(
        stations=stations,
        towns=static_result["towns"],
        allow_save=False,
        source_title=source_title,
        tdx_data_time=None,
        tdx_error=None,
    )


def _show_data_freshness(result: dict[str, Any]) -> None:
    """明確區分快照、即時資料和 API 更新失敗時保留的舊資料。"""
    update_time = _display_time(result["資料時間"])
    next_update = _display_time(result["下次更新"])
    captured_at = result["抓取時間"]

    if result["錯誤"] and captured_at is None:
        solara.Warning(
            f"{result['錯誤']}。目前沒有成功的即時資料，畫面改用隨附快照；"
            f"TDX UpdateTime 為 {update_time}。"
        )
    elif result["錯誤"]:
        solara.Warning(
            f"{result['錯誤']}。目前保留上次成功資料（取得時間：{_display_time(captured_at)}），"
            f"不是最新即時狀況；下次預計重試：{next_update}。"
        )
    elif captured_at is None:
        solara.Info(
            "開發／快照模式：目前讀取隨附快照，沒有呼叫 TDX API。"
            f"TDX UpdateTime：{update_time}。"
        )
    else:
        solara.Info(
            f"TDX UpdateTime：{update_time}；本次取得時間：{_display_time(captured_at)}；"
            f"下次預計更新：{next_update}。即時車況快取有效 {tdx.快取分鐘} 分鐘。"
        )


@solara.component
def _即時頁():
    refresh_count = use_定時檢查(60)
    static_response = solara.use_memo(_load_static_data_safe, dependencies=[])
    tdx_result = solara.use_memo(
        lambda: tdx.取得即時資料(COUNTY_CODE),
        dependencies=[refresh_count],
    )
    selected_town, set_selected_town = solara.use_state(ALL_TOWNS)
    selected_station_uid, set_selected_station_uid = solara.use_state(None)

    solara.Title("屏東縣 YouBike 即時監控")
    solara.Style(
        """
        @media (max-width: 600px) {
            .mobile-app {
                box-sizing: border-box;
                width: 100%;
                max-width: 100%;
                min-width: 0;
                overflow-wrap: anywhere;
            }
            .mobile-app,
            .mobile-app * {
                box-sizing: border-box;
                min-width: 0;
            }
            .mobile-app .v-row {
                width: 100%;
                max-width: 100%;
                margin-left: 0;
                margin-right: 0;
            }
            .mobile-app .v-col,
            .mobile-app .v-card,
            .mobile-app .v-alert {
                width: 100%;
                max-width: 100%;
            }
            .mobile-app .v-alert__content,
            .mobile-app .v-alert__content > *,
            .mobile-app p,
            .mobile-app .v-card-title,
            .mobile-app .v-card-text {
                white-space: normal;
                overflow-wrap: anywhere;
            }
            .mobile-app .leaflet-container,
            .mobile-app .js-plotly-plot {
                width: 100% !important;
                max-width: 100% !important;
            }
            .mobile-app .v-data-table__wrapper {
                max-width: 100%;
                overflow-x: auto;
            }
        }
        """
    )

    if static_response["error"]:
        solara.Error(f"讀取站點或鄉鎮界線失敗：{static_response['error']}")
        return

    static_result = static_response["data"]
    towns = static_result["towns"]
    all_stations = _prepare_current_stations(
        tdx_result["表"],
        static_result["stations"],
        towns,
    )
    town_options = [ALL_TOWNS] + sorted(
        towns["TOWNNAME"].astype(str).str.strip().dropna().unique().tolist()
    )
    if selected_town not in town_options:
        selected_town = ALL_TOWNS

    filtered = all_stations
    if selected_town != ALL_TOWNS:
        filtered = all_stations.loc[all_stations["鄉鎮市區"] == selected_town].copy()

    map_response = solara.use_memo(
        lambda: _build_map_safe(
            filtered,
            towns,
            selected_town,
            set_selected_station_uid,
        ),
        dependencies=[selected_town],
    )

    if not map_response["error"]:
        _update_map_station_data(map_response["map"], filtered)

    def change_town(value: str) -> None:
        set_selected_town(value)
        set_selected_station_uid(None)

    with solara.Column(
        gap="12px",
        classes=["mobile-app"],
        style={"width": "100%", "maxWidth": "100%", "minWidth": "0"},
    ):
        solara.Markdown(
            "# 屏東縣 YouBike 即時監控\n"
            "選擇鄉鎮市區後，地圖、站點表格、可租車數圖表與狀態統計會同步篩選。"
        )
        with solara.ColumnsResponsive(12, medium=6):
            solara.Select(
                label="行政區",
                values=town_options,
                value=selected_town,
                on_value=change_town,
            )
            solara.Markdown(
                "**資料來源**：運輸資料流通服務平臺（TDX）屏東縣 YouBike 站點與即時車位資料  \n"
                f"**TDX UpdateTime**：{_display_time(tdx_result['資料時間'])}  \n"
                f"**下次預計更新**：{_display_time(tdx_result['下次更新'])}  \n"
                f"**本次啟動後 TDX API 呼叫次數**：{tdx_result['呼叫次數']}  \n"
                f"**期中作品站點清冊時間**：{_display_time(static_result['catalog_time'])}"
            )

        _show_data_freshness(tdx_result)
        if tdx_result["沒有座標"]:
            solara.Warning(
                f"有 {tdx_result['沒有座標']} 個 TDX 車況站點找不到站點座標，"
                "這些站不會顯示在地圖上。"
            )

        available = pd.to_numeric(filtered["AvailableRentBikes"], errors="coerce")
        capacity = pd.to_numeric(filtered["BikesCapacity"], errors="coerce")
        total_available = "—" if available.notna().sum() == 0 else f"{int(available.sum()):,}"
        total_capacity = "—" if capacity.notna().sum() == 0 else f"{int(capacity.sum()):,}"
        station_count = len(filtered)

        with solara.ColumnsResponsive(12, small=4):
            with solara.Card("站點數"):
                solara.Markdown(f"## {station_count:,}")
            with solara.Card("目前可租車數"):
                solara.Markdown(f"## {total_available}")
            with solara.Card("站點總容量"):
                solara.Markdown(f"## {total_capacity}")

        status_values = filtered["狀態"]
        operating_count = int((status_values != "暫停營運").sum())
        empty_count = int((status_values == "空車").sum())
        full_count = int((status_values == "滿站").sum())
        paused_count = int((status_values == "暫停營運").sum())
        normal_count = int((status_values == "正常").sum())
        empty_ratio = "—" if operating_count == 0 else f"{empty_count / operating_count:.1%}"
        full_ratio = "—" if operating_count == 0 else f"{full_count / operating_count:.1%}"

        with solara.ColumnsResponsive(12, small=6, medium=3):
            with solara.Card("正常營運"):
                solara.Markdown(f"## {normal_count:,} 站")
            with solara.Card("空車"):
                solara.Markdown(f"## {empty_count:,} 站（{empty_ratio}）")
            with solara.Card("滿站"):
                solara.Markdown(f"## {full_count:,} 站（{full_ratio}）")
            with solara.Card("暫停營運"):
                solara.Markdown(f"## {paused_count:,} 站")
        solara.Markdown(
            f"空車與滿站比例的分母是營運中的站：{operating_count:,} 站"
            "（不含暫停營運站）。"
        )

        if map_response["error"]:
            solara.Error(f"建立地圖失敗：{map_response['error']}")
            return

        with solara.ColumnsResponsive(12, large=[7, 5]):
            with solara.Card("屏東縣站點地圖"):
                solara.display(map_response["map"])
                _show_station_legend()
                solara.Markdown(
                    "點擊站點可查看詳細資料；每 60 秒更新圖層時會保留地圖縮放位置。"
                )

            with solara.Column(gap="12px"):
                selected = filtered.loc[
                    filtered["StationUID"].astype(str) == str(selected_station_uid)
                ] if selected_station_uid else pd.DataFrame()

                with solara.Card("站點資訊"):
                    if selected.empty:
                        solara.Info("點選地圖站點或圖表長條，即可查看站名與可租車數。")
                    else:
                        station = selected.iloc[0]
                        name = station.get("StationName.Zh_tw", "未提供")
                        available_bikes = _availability_text(
                            station.get("AvailableRentBikes")
                        )
                        return_bikes = _availability_text(
                            station.get("AvailableReturnBikes")
                        )
                        solara.Markdown(
                            f"### {name}\n"
                            f"- 鄉鎮市區：{station.get('鄉鎮市區', '未匹配')}\n"
                            f"- 目前狀態：**{station.get('狀態', '未提供')}**\n"
                            f"- 可租車數：**{available_bikes}**\n"
                            f"- 可還車位：{return_bikes}\n"
                            f"- 站點容量：{_availability_text(station.get('BikesCapacity'))}\n"
                            f"- 站點編號：{station.get('StationID', '未提供')}"
                        )

                chart_data = filtered.dropna(subset=["AvailableRentBikes"]).copy()
                if chart_data.empty:
                    with solara.Card("各站可租車數"):
                        solara.Info("目前沒有可繪製的車況資料。")
                else:
                    chart_data["AvailableRentBikes"] = pd.to_numeric(
                        chart_data["AvailableRentBikes"], errors="coerce"
                    )
                    chart_data = chart_data.sort_values(
                        "AvailableRentBikes", ascending=False
                    ).head(15)
                    chart_data = chart_data.sort_values(
                        "AvailableRentBikes", ascending=True
                    )

                    def handle_chart_click(click_data: dict[str, Any]) -> None:
                        points = click_data.get("points", {}) if click_data else {}
                        indexes = points.get("point_indexes", [])
                        if indexes:
                            row_index = int(indexes[0])
                            if 0 <= row_index < len(chart_data):
                                uid = chart_data.iloc[row_index]["StationUID"]
                                set_selected_station_uid(str(uid))

                    figure = px.bar(
                        chart_data,
                        x="AvailableRentBikes",
                        y="StationName.Zh_tw",
                        orientation="h",
                        labels={
                            "AvailableRentBikes": "可租車數",
                            "StationName.Zh_tw": "站名",
                        },
                        title="可租車數最多的 15 個站點",
                    )
                    figure.update_layout(
                        height=max(300, min(440, len(chart_data) * 28 + 80)),
                        margin=dict(l=8, r=12, t=48, b=24),
                        yaxis_title=None,
                        xaxis_title="可租車數",
                        showlegend=False,
                    )
                    with solara.Card("各站可租車數"):
                        solara.FigurePlotly(figure, on_click=handle_chart_click)

        table_stations = filtered
        has_selected_station = False
        if selected_station_uid:
            selected_rows = filtered.loc[
                filtered["StationUID"].astype(str) == str(selected_station_uid)
            ]
            if not selected_rows.empty:
                table_stations = selected_rows
                has_selected_station = True

        table = table_stations[
            [
                "StationName.Zh_tw",
                "StationID",
                "鄉鎮市區",
                "狀態",
                "AvailableRentBikes",
                "AvailableReturnBikes",
                "BikesCapacity",
                "ServiceStatus",
            ]
        ].copy()
        table = table.rename(
            columns={
                "StationName.Zh_tw": "站名",
                "StationID": "站點編號",
                "AvailableRentBikes": "可租車數",
                "AvailableReturnBikes": "可還車位",
                "BikesCapacity": "站點容量",
                "ServiceStatus": "服務狀態代碼",
            }
        )
        table = table.sort_values(
            "可租車數", ascending=False, na_position="last"
        ).reset_index(drop=True)
        if has_selected_station:
            solara.Button(
                "顯示全部站點",
                on_click=lambda: set_selected_station_uid(None),
            )
        table_title = "站點資料表（所選站點）" if has_selected_station else f"站點資料表（{len(table):,} 站）"
        with solara.Card(table_title):
            solara.DataFrame(table, items_per_page=12, scrollable=True)

        solara.Markdown(
                "頁面每 60 秒重新檢查全站共用快取；即時車況快取有效 5 分鐘，"
                "因此檢查計時器不代表每 60 秒都會呼叫 TDX。地圖不載入底圖，只顯示鄉鎮界線與站點。"
        )


def _台灣時間文字(value: Any) -> str:
    """把歷史資料的時間欄位轉成台灣時間文字。"""
    if value is None or pd.isna(value):
        return "未提供"
    timestamp = pd.to_datetime(value, errors="coerce", utc=True)
    if pd.isna(timestamp):
        return str(value)
    return timestamp.tz_convert(TAIPEI_TZ).strftime("%Y-%m-%d %H:00")


@solara.component
def _歷史頁():
    """顯示資料概況、鄉鎮逐小時快照與空車、滿站比例。"""
    def _讀取概況() -> dict:
        try:
            return {"data": history.資料概況(), "error": None}
        except Exception as error:
            return {"data": None, "error": str(error)}

    概況回傳 = solara.use_memo(_讀取概況, dependencies=[])

    solara.Markdown(
        "# 屏東縣 YouBike 歷史頁\n"
        "歷史頁只讀取使用者放入本機的 Parquet，不呼叫 TDX API。"
    )

    if 概況回傳["error"]:
        solara.Error(f"讀取歷史資料失敗：{概況回傳['error']}")
        solara.Info(
            "請把 HW10 快照放入 "
            f"`{history.快照目錄}`，把 HW13 站點鄉鎮對照表放入 "
            f"`{history.HISTORY_DIR}`。"
        )
        return
    概況 = 概況回傳["data"]

    鄉鎮清單 = solara.use_memo(
        lambda: history.所有鄉鎮(),
        dependencies=[],
    )
    鄉鎮選項 = ["屏東縣（全縣）"] + 鄉鎮清單

    solara.Markdown(
        "**資料來源**：使用者匯入的 HW13 歷史 Parquet  \n"
        f"**歷史檔案**：`{概況['檔案']}`  \n"
        "**逐小時分組時間**：TDX `UpdateTime`（轉成臺灣時間）  \n"
        f"**資料時間範圍**：{_台灣時間文字(概況['時間起'])} 至 "
        f"{_台灣時間文字(概況['時間迄'])}  \n"
        f"**快照總數**：{概況['快照數']:,}；"
        f"**站點數**：{概況['站點數']:,}；**聯表列數**：{概況['列數']:,}  \n"
        "**這不是即時資料，不會自動更新。**"
    )

    檢視方式, 設檢視方式 = solara.use_state("選鄉鎮看各小時")
    solara.Select(
        label="歷史檢視方式",
        values=["選鄉鎮看各小時", "選小時比較各鄉鎮"],
        value=檢視方式,
        on_value=設檢視方式,
    )

    選鄉鎮, 設選鄉鎮 = solara.use_state(
        鄉鎮選項[0] if 鄉鎮選項 else "屏東縣（全縣）"
    )
    選小時文字, 設選小時文字 = solara.use_state(
        概況["時間迄"].tz_convert(TAIPEI_TZ).strftime("%Y-%m-%d %H:00")
    )

    if 檢視方式 == "選鄉鎮看各小時":
        solara.Select(
            label="行政區",
            values=鄉鎮選項,
            value=選鄉鎮,
            on_value=設選鄉鎮,
        )

        if 選鄉鎮 == "屏東縣（全縣）":
            小時表 = history.鄉鎮小時(None)
        else:
            小時表 = history.鄉鎮小時(選鄉鎮)

        if 小時表.empty:
            solara.Info("所選鄉鎮沒有可用歷史快照，顯示無資料。")
            return

        顯示表 = 小時表.copy()
        顯示表["小時文字"] = 顯示表["小時"].map(_台灣時間文字)
        顯示表["空車比例百分比"] = 顯示表["空車比例"].map(
            lambda value: "—" if pd.isna(value) else f"{value:.1%}"
        )

        圖表表 = 顯示表.drop(columns=["小時"], errors="ignore").rename(
            columns={"小時文字": "小時"}
        ).copy()
        圖表表["空車比例"] = pd.to_numeric(
            圖表表["空車比例"], errors="coerce"
        ) * 100
        圖表時間 = 圖表表["小時"].astype(str).tolist()
        圖表比例 = [
            None if pd.isna(value) else float(value)
            for value in 圖表表["空車比例"].tolist()
        ]
        figure = go.Figure()
        figure.add_trace(
            go.Scatter(
                x=圖表時間,
                y=圖表比例,
                mode="lines+markers",
                name="空車比例",
                line={"color": "#D55E00"},
                marker={"color": "#D55E00", "size": 8},
            )
        )
        figure.update_layout(
            height=420,
            yaxis=dict(range=[0, 100]),
            xaxis=dict(title="台灣時間"),
            yaxis_title="空車比例（%）",
            showlegend=False,
            margin=dict(l=48, r=12, t=48, b=48),
        )
        with solara.Card("逐小時空車比例"):
            solara.FigurePlotly(figure)

        資料表 = 顯示表[
            [
                "小時文字",
                "快照數",
                "站點數",
                "營運站次",
                "可計算站次",
                "空車站次",
                "空車比例百分比",
            ]
        ].rename(columns={"小時文字": "台灣時間"})
        with solara.Card("歷史逐小時資料表"):
            solara.DataFrame(資料表, items_per_page=12, scrollable=True)
        return

    全縣小時表 = history.鄉鎮小時(None)
    if 全縣小時表.empty:
        solara.Info("沒有可用歷史快照，顯示無資料。")
        return

    小時選項 = 全縣小時表["小時"].tolist()
    小時文字選項 = [_台灣時間文字(value) for value in 小時選項]
    if 選小時文字 not in 小時文字選項:
        選小時文字 = 小時文字選項[-1]
    solara.Select(
        label="選擇小時",
        values=小時文字選項,
        value=選小時文字,
        on_value=設選小時文字,
    )
    小時索引 = 小時文字選項.index(選小時文字)
    選小時 = pd.Timestamp(小時選項[小時索引])
    比較表 = history.指定小時各鄉鎮(選小時.isoformat())
    if 比較表.empty:
        solara.Info("所選小時沒有可計算資料，顯示無資料。")
        return

    比較表 = 比較表.copy()
    比較表["空車比例百分比"] = 比較表["空車比例"].map(
        lambda value: "無資料" if pd.isna(value) else f"{value:.1%}"
    )
    顯示比較表 = 比較表[
        ["鄉鎮市區", "快照數", "空車站次", "可計算站次", "空車比例百分比"]
    ].rename(columns={"空車比例百分比": "空車比例"})
    with solara.Card("指定小時各鄉鎮比較"):
        solara.DataFrame(顯示比較表, items_per_page=20, scrollable=True)


@solara.component
def _使用說明底欄():
    """顯示資料備援方式、查詢限制與瀏覽器保存範圍。"""
    solara.Markdown(
        "---\n"
        "### 資料與使用說明\n"
        "- **API 失敗備援**：即時頁更新失敗且有上次成功資料時，會保留上次成功車況並標示非最新；"
        "完全沒有成功資料時，會改用隨附快照，並明確標示快照性質。\n"
        "- **即時資料更新**：即時頁每 60 秒檢查全站共用快取；即時車況快取有效 5 分鐘，"
        "檢查計時器不代表每次都會呼叫 TDX。\n"
        "- **快照與歷史頁**：瀏覽器快照頁與歷史頁不呼叫 TDX，也不會自動輪詢。\n"
        "- **搜尋限制**：目前只支援屏東縣；搜尋距離是直線距離，不代表實際步行或騎乘路線。\n"
        "- **瀏覽器收藏**：地點、收藏站點與自訂站名保存在目前瀏覽器的 localStorage，"
        "不同裝置或瀏覽器不會自動同步。\n"
        "- **TDX 額度**：基礎會員每月 3 點、每把金鑰每分鐘 5 次；即時頁使用全站共用快取，"
        "避免使用者操作造成重複呼叫。"
    )


@solara.component
def Page():
    """在專題即時查詢、瀏覽器快照與歷史統計之間切換。"""
    頁面模式, 設頁面模式 = solara.use_state("即時查詢")
    solara.Title("屏東縣 YouBike 出發與目的地查詢")
    solara.Select(
        label="頁面",
        values=["即時查詢", "瀏覽器快照", "歷史頁"],
        value=頁面模式,
        on_value=設頁面模式,
    )
    if 頁面模式 == "歷史頁":
        _歷史頁()
    elif 頁面模式 == "瀏覽器快照":
        _瀏覽器快照頁()
    else:
        _專題即時頁()
    _使用說明底欄()


if __name__ == "__main__":
    # 直接以 Python 執行時提示正確的 Solara 啟動方式。
    print("請使用：solara run app.py") 
