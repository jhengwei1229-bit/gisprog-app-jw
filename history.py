"""DuckDB 歷史 YouBike 資料查詢。

歷史檔案由使用者自行放入 data/history/；這個模組不會呼叫 TDX API，
也不會修改使用者提供的 Parquet 檔案。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd


HISTORY_DIR = Path(__file__).resolve().parent / "data" / "history"


def _找歷史檔案() -> list[Path]:
    """回傳可使用的歷史 Parquet 檔案清單。"""
    if not HISTORY_DIR.exists():
        return []
    return sorted(HISTORY_DIR.rglob("*.parquet"))


def _選擇資料檔案() -> Path:
    """選擇歷史資料檔；不存在時提供清楚的錯誤訊息。"""
    files = _找歷史檔案()
    if not files:
        raise FileNotFoundError(
            f"找不到歷史資料：請將使用者準備的 Parquet 放入 {HISTORY_DIR}"
        )

    for file in files:
        name = file.name.lower()
        if "app_history" in str(file).lower() or "站點" in name:
            return file
    return files[0]


def _連線() -> duckdb.DuckDBPyConnection:
    """建立唯讀用途的 DuckDB 連線並關閉外部檔案存取。"""
    connection = duckdb.connect(database=":memory:")
    connection.execute("SET enable_external_access=false")
    return connection


def 資料概況() -> dict:
    """回傳歷史資料檔案、站點數、列數與台灣時間範圍。"""
    file = _選擇資料檔案()
    connection = _連線()
    try:
        table = connection.execute(
            "SELECT * FROM read_parquet(?)",
            [str(file)],
        ).df()
    finally:
        connection.close()

    columns = set(table.columns)
    uid_column = "StationUID" if "StationUID" in columns else None
    uid_count = int(table[uid_column].nunique()) if uid_column else 0

    time_column = None
    for candidate in ("抓取時間", "觀測時間", "timestamp", "UpdateTime", "SrcUpdateTime"):
        if candidate in columns:
            time_column = candidate
            break

    start = None
    end = None
    if time_column:
        time_values = pd.to_datetime(table[time_column], errors="coerce", utc=True)
        valid = time_values.dropna()
        if not valid.empty:
            start = valid.min().tz_convert("Asia/Taipei")
            end = valid.max().tz_convert("Asia/Taipei")

    return {
        "檔案": str(file),
        "列數": int(len(table)),
        "欄位": table.columns.tolist(),
        "站點數": uid_count,
        "時間起": start,
        "時間迄": end,
    }


def _載入歷史表格() -> pd.DataFrame:
    """讀取一份歷史 Parquet；讀檔失敗會在畫面上直接呈現。"""
    file = _選擇資料檔案()
    connection = _連線()
    try:
        return connection.execute(
            "SELECT * FROM read_parquet(?)",
            [str(file)],
        ).df()
    finally:
        connection.close()


def _找欄位(columns: Iterable[str], candidates: Iterable[str]) -> str | None:
    column_set = set(columns)
    for candidate in candidates:
        if candidate in column_set:
            return candidate
    return None


def _每小時彙整(table: pd.DataFrame, 鄉鎮: str | None = None) -> pd.DataFrame:
    """依台灣時區每小時彙整快照列數、空車站數、滿站站數與可租車數。"""
    time_column = _找欄位(
        table.columns,
        ("抓取時間", "觀測時間", "timestamp", "UpdateTime", "SrcUpdateTime"),
    )
    town_column = _找欄位(table.columns, ("鄉鎮市區", "TOWNNAME", "town", "Town"))
    available_column = _找欄位(
        table.columns,
        ("可借車", "AvailableRentBikes"),
    )
    return_column = _找欄位(
        table.columns,
        ("可還空位", "AvailableReturnBikes"),
    )
    status_column = _找欄位(table.columns, ("ServiceStatus", "服務狀態"))

    if time_column is None:
        raise ValueError("歷史資料缺少可判讀的時間欄位")

    result = table.copy()
    result["_時間"] = pd.to_datetime(result[time_column], errors="coerce", utc=True)
    result = result[result["_時間"].notna()].copy()
    result["_時間"] = result["_時間"].dt.tz_convert("Asia/Taipei")
    result["_小時"] = result["_時間"].dt.floor("h")

    if 鄉鎮 and town_column:
        result = result[result[town_column].astype(str).str.strip() == 鄉鎮]

    if result.empty:
        return pd.DataFrame(
            columns=["小時", "快照筆數", "營運站數", "空車站數", "滿站站數", "空車比例", "滿站比例"]
        )

    if available_column:
        result["_可借車"] = pd.to_numeric(result[available_column], errors="coerce")
    else:
        result["_可借車"] = pd.NA

    if return_column:
        result["_可還空位"] = pd.to_numeric(result[return_column], errors="coerce")
    else:
        result["_可還空位"] = pd.NA

    if status_column:
        result["_營運"] = pd.to_numeric(result[status_column], errors="coerce").fillna(-1) == 1
    else:
        result["_營運"] = True

    uid_column = _找欄位(table.columns, ("StationUID", "station_uid"))
    if uid_column:
        rows = result.groupby("_小時", sort=True).agg(
            快照筆數=("_時間", "size"),
            站點數=(uid_column, "nunique"),
        )
    else:
        rows = result.groupby("_小時", sort=True).agg(快照筆數=("_時間", "size"))
        rows["站點數"] = rows["快照筆數"]

    result["_空車"] = result["_營運"] & result["_可借車"].fillna(0).eq(0)
    result["_滿站"] = result["_營運"] & result["_可還空位"].fillna(1).eq(0)
    grouped = result.groupby("_小時", sort=True).agg(
        營運站數=("_營運", "sum"),
        空車站數=("_空車", "sum"),
        滿站站數=("_滿站", "sum"),
    )
    result = rows.join(grouped).reset_index()
    result = result.rename(columns={"_小時": "小時"})
    result["營運站數"] = result["營運站數"].astype("Int64")
    result["空車站數"] = result["空車站數"].astype("Int64")
    result["滿站站數"] = result["滿站站數"].astype("Int64")
    result["空車比例"] = result["空車站數"] / result["營運站數"]
    result["滿站比例"] = result["滿站站數"] / result["營運站數"]
    result["空車比例"] = result["空車比例"].replace([float("inf"), -float("inf")], pd.NA)
    result["滿站比例"] = result["滿站比例"].replace([float("inf"), -float("inf")], pd.NA)
    return result


def 鄉鎮小時(鄉鎮: str | None) -> pd.DataFrame:
    """回傳指定鄉鎮的逐小時歷史彙整。"""
    table = _載入歷史表格()
    return _每小時彙整(table, 鄉鎮)


def 所有鄉鎮() -> list[str]:
    """回傳歷史資料中可選的鄉鎮市區清單。"""
    table = _載入歷史表格()
    town_column = _找欄位(table.columns, ("鄉鎮市區", "TOWNNAME", "town", "Town"))
    if town_column is None:
        return []
    towns = table[town_column].dropna().astype(str).str.strip()
    return sorted(towns[towns != ""].unique().tolist())
