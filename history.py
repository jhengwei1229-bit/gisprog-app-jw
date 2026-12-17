"""DuckDB 歷史 YouBike 資料查詢。

資料來源只讀取使用者提供的 HW10 快照與 HW13 鄉鎮對照表，
不呼叫 TDX API，也不修改 data/ 裡的原始檔案。
"""

from __future__ import annotations

import gzip
import json
import os
import re
from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd


HISTORY_DIR = Path(
    os.getenv("YOUBIKE_HISTORY_DIR", str(Path(__file__).resolve().parent / "data" / "history"))
)
RAW_HISTORY_DIR = Path(__file__).resolve().parent / "data" / "raw" / "tdx" / "availability"
PROCESSED_HISTORY_DIR = Path(__file__).resolve().parent / "data" / "processed" / "app_history"
SNAPSHOT_DIR = Path(__file__).resolve().parent / "data" / "snapshot"


def _找歷史檔案() -> list[Path]:
    """尋找 HW13 已整理出的歷史 Parquet 或查詢用資料。"""
    files: list[Path] = []
    project_root = Path(__file__).resolve().parent
    for file in project_root.glob("*PingtungCounty*.parquet"):
        if "站點" not in file.name:
            continue
        files.append(file)
    for file in project_root.glob("站點鄉鎮*.parquet"):
        files.append(file)
    for folder in (HISTORY_DIR, PROCESSED_HISTORY_DIR):
        if folder.exists():
            files.extend(folder.rglob("*.parquet"))
            files.extend(folder.rglob("*.csv"))
    mapping_env = os.getenv("YOUBIKE_MAPPING_FILE")
    if mapping_env:
        files.append(Path(mapping_env).expanduser())
    return sorted(set(files), key=lambda path: str(path))


def _找對照表() -> Path:
    """尋找包含 StationUID 與鄉鎮市區的 HW13 對照表。"""
    mapping_env = os.getenv("YOUBIKE_MAPPING_FILE")
    if mapping_env:
        file = Path(mapping_env).expanduser()
        if file.exists():
            return file

    for file in _找歷史檔案():
        name = file.name.lower()
        if "站點" in file.name and ("鄉鎮" in file.name or "town" in name):
            return file
        if "station" in name and ("town" in name or "鄉鎮" in name):
            return file
    raise FileNotFoundError(
        "找不到 HW13 鄉鎮對照表。請提供名稱含「站點鄉鎮」或 "
        "「StationUID、鄉鎮市區」欄位的 Parquet／CSV。"
    )


def _找快照檔案() -> list[Path]:
    """尋找 HW10 的多份 availability 快照，不含 station 清冊快照。"""
    raw_history_env = os.getenv("YOUBIKE_RAW_HISTORY_DIR")
    project_root = Path(__file__).resolve().parent
    prioritized_folders = [
        project_root,
        project_root / "data" / "raw" / "tdx",
        RAW_HISTORY_DIR,
        HISTORY_DIR,
        PROCESSED_HISTORY_DIR,
    ]
    if raw_history_env:
        prioritized_folders.insert(0, Path(raw_history_env).expanduser())

    def find_in(folders: list[Path]) -> list[Path]:
        found: list[Path] = []
        for folder in folders:
            if not folder.exists():
                continue
            for pattern in ("*.json.gz", "*.json", "*.csv", "*.parquet"):
                candidates = folder.glob(pattern) if folder == project_root else folder.rglob(pattern)
                for file in candidates:
                    name = file.name.lower()
                    if "station" in name or "站點" in name:
                        continue
                    if (
                        "availability" in name
                        or "avail" in name
                        or "快照" in name
                        or re.search(r"PingtungCounty_20\d{6}", file.name)
                    ):
                        found.append(file)
        return sorted(set(found), key=lambda path: str(path))

    files = find_in(prioritized_folders)
    if files:
        return files
    return find_in([SNAPSHOT_DIR])


def _讀快照檔案(file: Path) -> pd.DataFrame:
    """讀取單份 HW10 availability 快照並補上抓取時間欄位。"""
    if file.suffix == ".csv":
        table = pd.read_csv(
            file,
            dtype={"StationUID": str, "StationID": str},
        )
    elif file.suffix == ".parquet":
        connection = duckdb.connect(database=":memory:")
        try:
            table = connection.execute(
                "SELECT * FROM read_parquet(?)",
                [str(file)],
            ).df()
        finally:
            connection.close()
        table["StationUID"] = table["StationUID"].astype(str)
    else:
        opener = gzip.open if file.name.endswith(".gz") else open
        with opener(file, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict):
            payload = payload.get("data") or payload.get("value") or payload
        table = pd.DataFrame(payload)

    if "StationUID" not in table.columns:
        raise ValueError(f"快照缺少 StationUID：{file}")

    table = table.copy()
    table["StationUID"] = table["StationUID"].astype(str).str.strip()
    table = table.rename(
        columns={
            "可借車": "AvailableRentBikes",
            "可還空位": "AvailableReturnBikes",
            "狀態代碼": "ServiceStatus",
        }
    )

    if "抓取時間" in table.columns:
        capture_time = table["抓取時間"]
    elif "captured_at" in table.columns:
        capture_time = table["captured_at"]
    elif "timestamp" in table.columns:
        capture_time = table["timestamp"]
    else:
        match = re.search(
            r"(20\d{2})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})(\d{2})?",
            file.name,
        )
        if match:
            year, month, day, hour, minute, second = match.groups()
            capture_time = (
                f"{year}-{month}-{day}T{hour}:{minute}:{second or '00'}+08:00"
            )
        elif "UpdateTime" in table.columns:
            capture_time = table["UpdateTime"]
        else:
            raise ValueError(f"無法判讀快照抓取時間：{file}")

    table["抓取時間"] = capture_time
    table["_來源檔案"] = file.name
    return table


def _讀對照表(file: Path) -> pd.DataFrame:
    """載入 HW13 StationUID → 鄉鎮對照表。"""
    if file.suffix == ".csv":
        table = pd.read_csv(file, dtype={"StationUID": str})
    else:
        connection = duckdb.connect(database=":memory:")
        try:
            table = connection.execute(
                "SELECT * FROM read_parquet(?)",
                [str(file)],
            ).df()
        finally:
            connection.close()
        table["StationUID"] = table["StationUID"].astype(str)

    uid_column = "StationUID" if "StationUID" in table.columns else None
    town_column = None
    for candidate in ("鄉鎮市區", "TOWNNAME", "town", "Town"):
        if candidate in table.columns:
            town_column = candidate
            break

    if uid_column is None or town_column is None:
        raise ValueError(
            f"對照表缺少 StationUID 或鄉鎮欄位：{file}"
        )

    return table[[uid_column, town_column]].rename(
        columns={uid_column: "StationUID", town_column: "鄉鎮市區"}
    ).drop_duplicates("StationUID")


def _連線與歷史表() -> tuple[duckdb.DuckDBPyConnection, pd.DataFrame]:
    """建立 DuckDB 表，關閉外部存取後回傳已接上鄉鎮的歷史表。"""
    snapshot_files = _找快照檔案()
    if not snapshot_files:
        raise FileNotFoundError(
            "找不到 HW10 快照：請將 13 份 availability 快照放入 "
            "data/raw/tdx/availability 或 data/history。"
        )

    snapshot_tables = [_讀快照檔案(file) for file in snapshot_files]
    snapshot_table = pd.concat(snapshot_tables, ignore_index=True)
    snapshot_table["StationUID"] = snapshot_table["StationUID"].astype(str).str.strip()
    snapshot_table["抓取時間"] = pd.to_datetime(
        snapshot_table["抓取時間"], errors="coerce", utc=True
    )
    snapshot_table = snapshot_table[snapshot_table["抓取時間"].notna()].copy()

    mapping_file = _找對照表()
    mapping_table = _讀對照表(mapping_file)
    mapping_table["StationUID"] = mapping_table["StationUID"].astype(str).str.strip()

    connection = duckdb.connect(database=":memory:")
    connection.register("hw10快照", snapshot_table)
    connection.register("hw13對照", mapping_table)
    connection.execute(
        """
        CREATE TEMP TABLE 歷史聯表 AS
        SELECT s.*, m.鄉鎮市區
        FROM hw10快照 AS s
        INNER JOIN hw13對照 AS m
          ON s.StationUID = m.StationUID
        """
    )
    connection.execute("SET enable_external_access=false")

    joined = connection.execute(
        "SELECT * FROM 歷史聯表"
    ).df()
    return connection, joined


def 資料概況() -> dict:
    """回傳資料檔案、站點數、列數與台灣時間範圍。"""
    connection, table = _連線與歷史表()
    try:
        snapshot_count = int(
            connection.execute(
                "SELECT COUNT(DISTINCT 抓取時間) FROM 歷史聯表"
            ).fetchone()[0]
        )
        mapping_file = _找對照表()
        snapshot_files = _找快照檔案()
    finally:
        connection.close()

    time_values = pd.to_datetime(table["抓取時間"], errors="coerce", utc=True)
    valid = time_values.dropna()
    start = valid.min().tz_convert("Asia/Taipei") if not valid.empty else None
    end = valid.max().tz_convert("Asia/Taipei") if not valid.empty else None

    return {
        "檔案": str(mapping_file),
        "快照檔案數": len(snapshot_files),
        "快照數": snapshot_count,
        "列數": int(len(table)),
        "欄位": table.columns.tolist(),
        "站點數": int(table["StationUID"].nunique()),
        "時間起": start,
        "時間迄": end,
    }


def _找欄位(columns: Iterable[str], candidates: Iterable[str]) -> str | None:
    column_set = set(columns)
    for candidate in candidates:
        if candidate in column_set:
            return candidate
    return None


def 鄉鎮小時(
    鄉鎮: str | None = None,
    小時: str | None = None,
) -> pd.DataFrame:
    """使用 DuckDB ? 綁定鄉鎮與小時，依不同抓取時間計算快照數。"""
    connection, _ = _連線與歷史表()
    try:
        connection.execute(
            "SET TimeZone='Asia/Taipei'"
        )
        where_sql = "WHERE 1=1"
        parameters: list[object] = []
        if 鄉鎮:
            where_sql += " AND 鄉鎮市區 = ?"
            parameters.append(鄉鎮)
        if 小時:
            where_sql += " AND date_trunc('hour', 抓取時間) = CAST(? AS TIMESTAMP)"
            parameters.append(小時)

        result = connection.execute(
            f"""
            SELECT
                date_trunc('hour', 抓取時間) AS 小時,
                COUNT(DISTINCT 抓取時間) AS 快照數,
                COUNT(DISTINCT StationUID) AS 站點數,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                ) AS 營運站數,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                      AND COALESCE(CAST(AvailableRentBikes AS INTEGER), 0) = 0
                ) AS 空車站數,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                      AND COALESCE(CAST(AvailableReturnBikes AS INTEGER), 1) = 0
                ) AS 滿站站數
            FROM 歷史聯表
            {where_sql}
            GROUP BY 1
            ORDER BY 1
            """,
            parameters,
        ).df()
    finally:
        connection.close()

    if result.empty:
        return pd.DataFrame(
            columns=[
                "小時",
                "快照數",
                "站點數",
                "營運站數",
                "空車站數",
                "滿站站數",
                "空車比例",
                "滿站比例",
            ]
        )

    result["空車比例"] = result["空車站數"] / result["營運站數"]
    result["滿站比例"] = result["滿站站數"] / result["營運站數"]
    result["空車比例"] = result["空車比例"].fillna(0)
    result["滿站比例"] = result["滿站比例"].fillna(0)
    return result


def 所有鄉鎮() -> list[str]:
    """回傳對照表中可選的鄉鎮市區清單。"""
    connection, table = _連線與歷史表()
    try:
        towns = table["鄉鎮市區"].dropna().astype(str).str.strip()
    finally:
        connection.close()
    return sorted(towns[towns != ""].unique().tolist())
