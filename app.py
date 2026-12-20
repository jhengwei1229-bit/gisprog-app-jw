"""屏東縣 YouBike 即時監控地圖。

將本檔放在 GISprog 專案根目錄，執行：solara run app.py
可用環境變數 YOUBIKE_PROJECT_ROOT、YOUBIKE_STATION_CSV 與
YOUBIKE_TOWN_SHP 指定專案根目錄、站點 CSV 及鄉鎮界線檔。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

import geopandas as gpd
import leafmap.leafmap as leafmap
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import solara
from ipyleaflet import FullScreenControl, GeoJSON, ScaleControl
from shapely.geometry import Point

import tdx
import history

TAIPEI_TZ = timezone(timedelta(hours=8))
ALL_TOWNS = "屏東縣（全縣）"
COUNTY_CODE = "PingtungCounty"
MAP_STATION_LAYER = "YouBike 站點（點擊查看）"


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
                "頁面每 60 秒重新檢查全站共用快取；即時車況快取有效 10 分鐘，"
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
def Page():
    """在即時頁與歷史頁之間切換。"""
    頁面模式, 設頁面模式 = solara.use_state("即時監控")
    solara.Title("屏東縣 YouBike 即時監控與歷史")
    solara.Select(
        label="頁面",
        values=["即時監控", "歷史頁"],
        value=頁面模式,
        on_value=設頁面模式,
    )
    if 頁面模式 == "歷史頁":
        _歷史頁()
    else:
        _即時頁()


if __name__ == "__main__":
    # 直接以 Python 執行時提示正確的 Solara 啟動方式。
    print("請使用：solara run app.py") 
