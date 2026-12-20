"""DuckDB 歷史 YouBike 資料查詢。

歷史資料只從指定目錄讀取，不呼叫 TDX API，也不修改 data/ 原始檔案。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import duckdb
import pandas as pd


專案根目錄 = Path(__file__).resolve().parent
HISTORY_DIR = Path(
    os.getenv("YOUBIKE_HISTORY_DIR", str(專案根目錄 / "data" / "history"))
)
快照目錄 = Path(
    os.getenv("YOUBIKE_HISTORY_AVAILABILITY_DIR", str(HISTORY_DIR / "availability"))
)
對照檔路徑 = os.getenv("YOUBIKE_MAPPING_FILE")


def _找快照檔案() -> list[Path]:
    """只讀指定快照目錄中的 availability Parquet；不要混入其他批次。"""
    if not 快照目錄.exists():
        return []
    files = sorted(快照目錄.glob("*.parquet"))
    return [
        file
        for file in files
        if "station" not in file.name.lower()
        and "站點" not in file.name
    ]


def _找對照表() -> Path:
    """尋找 HW13 StationUID 到鄉鎮信息的對照表。"""
    if 對照檔路徑:
        file = Path(對照檔路徑).expanduser()
        if file.exists():
            return file

    candidates = sorted(HISTORY_DIR.glob("*.parquet")) + sorted(HISTORY_DIR.glob("*.csv"))
    for file in candidates:
        name = file.name.lower()
        if "station" in name and ("town" in name or "鄉鎮" in name):
            return file
        if "站點" in file.name and "鄉鎮" in file.name:
            return file
    raise FileNotFoundError(
        "找不到 HW13 對照表。請把站點鄉鎮 Parquet 放在 "
        f"{HISTORY_DIR}，或設定 YOUBIKE_MAPPING_FILE。"
    )


def _讀對照表(file: Path) -> pd.DataFrame:
    """讀取 StationUID 與鄉鎮欄位，並只保留唯一的一筆站點對照。"""
    cursor = duckdb.connect(database=":memory:")
    try:
        if file.suffix.lower() == ".csv":
            table = pd.read_csv(file, dtype={"StationUID": str})
        else:
            table = cursor.execute(
                "SELECT * FROM read_parquet(?)",
                [str(file)],
            ).df()
    finally:
        cursor.close()

    town_column = None
    for candidate in ("鄉鎮市區", "TOWNNAME", "town", "Town"):
        if candidate in table.columns:
            town_column = candidate
            break
    if "StationUID" not in table.columns or town_column is None:
        raise ValueError("對照表必須有 StationUID 與鄉鎮市區欄位")

    result = table[["StationUID", town_column]].rename(
        columns={town_column: "鄉鎮市區"}
    ).copy()
    result["StationUID"] = result["StationUID"].astype(str).str.strip()
    result["鄉鎮市區"] = result["鄉鎮市區"].astype(str).str.strip()
    return result.drop_duplicates("StationUID")


def _讀快照表(file: Path) -> pd.DataFrame:
    """讀取一份快照，只補抓取時間，不重複讀同一檔案。"""
    cursor = duckdb.connect(database=":memory:")
    try:
        table = cursor.execute(
            "SELECT * FROM read_parquet(?)",
            [str(file)],
        ).df()
    finally:
        cursor.close()

    if "StationUID" not in table.columns:
        raise ValueError(f"快照缺少 StationUID：{file.name}")

    table = table.copy()
    table["StationUID"] = table["StationUID"].astype(str).str.strip()
    table["_來源檔案"] = file.name

    if "UpdateTime" in table.columns:
        # HW13 Notebook 的逐小時統計以 TDX UpdateTime 分組。
        table["抓取時間"] = table["UpdateTime"]
    elif "抓取時間" not in table.columns:
        if "captured_at" in table.columns:
            table["抓取時間"] = table["captured_at"]
        elif "timestamp" in table.columns:
            table["抓取時間"] = table["timestamp"]
        else:
            match = re.search(r"(20\d{2})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})", file.name)
            if match:
                year, month, day, hour, minute = match.groups()
                table["抓取時間"] = f"{year}-{month}-{day}T{hour}:{minute}:00+08:00"
            elif "UpdateTime" in table.columns:
                table["抓取時間"] = table["UpdateTime"]
            else:
                raise ValueError(f"快照無法判讀抓取時間：{file.name}")

    table["抓取時間"] = pd.to_datetime(
        table["抓取時間"], errors="coerce", utc=True
    )
    return table


_連線: duckdb.DuckDBPyConnection | None = None
_建表錯誤: str | None = None
_快照檔案清單: list[Path] = []
_對照檔案: Path | None = None
_歷史聯表: pd.DataFrame | None = None


def _建立歷史表() -> None:
    """伺服器啟動時建立一次歷史聯表，後續查詢重用記憶體表。"""
    global _連線, _建表錯誤, _快照檔案清單, _對照檔案, _歷史聯表
    if _連線 is not None or _建表錯誤 is not None:
        return

    try:
        _快照檔案清單 = _找快照檔案()
        if not _快照檔案清單:
            raise FileNotFoundError(
                "找不到歷史快照。請把 HW10 快照放入 "
                f"{快照目錄}；本程式只讀此目錄，不會混入別批快照。"
            )

        _對照檔案 = _找對照表()
        mapping_table = _讀對照表(_對照檔案)
        snapshot_tables = [_讀快照表(file) for file in _快照檔案清單]
        snapshot_table = pd.concat(snapshot_tables, ignore_index=True)
        snapshot_table = snapshot_table[
            snapshot_table["抓取時間"].notna()
        ].copy()

        _連線 = duckdb.connect(database=":memory:")
        _連線.register("hw10快照", snapshot_table)
        _連線.register("hw13對照", mapping_table)
        _連線.execute(
            """
            CREATE TABLE 歷史聯表 AS
            SELECT s.*, m.鄉鎮市區
            FROM hw10快照 AS s
            INNER JOIN hw13對照 AS m
              ON s.StationUID = m.StationUID
            """
        )
        _連線.execute("SET TimeZone='Asia/Taipei'")
        _連線.execute("SET enable_external_access=false")
        _歷史聯表 = _連線.execute(
            "SELECT * FROM 歷史聯表"
        ).df()
    except Exception as error:
        _建表錯誤 = str(error)


_建立歷史表()


def 資料概況() -> dict:
    """回傳實際快照起訖時間、快照數與站點數。"""
    _建立歷史表()
    if _建表錯誤:
        raise FileNotFoundError(_建表錯誤)

    cursor = _連線.cursor()
    try:
        result = cursor.execute(
            """
            SELECT
                COUNT(DISTINCT 抓取時間) AS 快照數,
                COUNT(DISTINCT StationUID) AS 站點數,
                COUNT(*) AS 列數,
                MIN(抓取時間) AS 時間起,
                MAX(抓取時間) AS 時間迄
            FROM 歷史聯表
            """
        ).fetchone()
    finally:
        cursor.close()

    return {
        "檔案": str(_對照檔案),
        "快照檔案數": len(_快照檔案清單),
        "快照數": int(result[0]),
        "站點數": int(result[1]),
        "列數": int(result[2]),
        "時間起": pd.Timestamp(result[3]).tz_convert("Asia/Taipei"),
        "時間迄": pd.Timestamp(result[4]).tz_convert("Asia/Taipei"),
    }


def 鄉鎮小時(
    鄉鎮: str | None = None,
    小時: str | None = None,
) -> pd.DataFrame:
    """依台灣時間逐小時彙整；鄉鎮與小時都使用 ? 綁定。"""
    _建立歷史表()
    if _建表錯誤:
        raise FileNotFoundError(_建表錯誤)

    where_sql = "WHERE 1=1"
    parameters: list[object] = []
    if 鄉鎮:
        where_sql += " AND 鄉鎮市區 = ?"
        parameters.append(鄉鎮)
    if 小時:
        where_sql += " AND date_trunc('hour', 抓取時間) = CAST(? AS TIMESTAMP)"
        parameters.append(小時)

    cursor = _連線.cursor()
    try:
        result = cursor.execute(
            f"""
            SELECT
                date_trunc('hour', 抓取時間) AS 小時,
                COUNT(DISTINCT 抓取時間) AS 快照數,
                COUNT(DISTINCT StationUID) AS 站點數,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                ) AS 營運站次,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                      AND AvailableRentBikes IS NOT NULL
                ) AS 可計算站次,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                      AND AvailableRentBikes IS NOT NULL
                      AND CAST(AvailableRentBikes AS INTEGER) = 0
                ) AS 空車站次
            FROM 歷史聯表
            {where_sql}
            GROUP BY 1
            ORDER BY 1
            """,
            parameters,
        ).df()
    finally:
        cursor.close()

    if result.empty:
        return pd.DataFrame(columns=[
            "小時", "快照數", "站點數", "營運站次",
            "可計算站次", "空車站次", "空車比例",
        ])

    result["空車比例"] = result["空車站次"] / result["可計算站次"]
    result["空車比例"] = result["空車比例"].where(result["可計算站次"] > 0)
    return result


def 指定小時各鄉鎮(小時: str) -> pd.DataFrame:
    """選一個小時，使用參數綁定比較各鄉鎮的空車站次與比例。"""
    _建立歷史表()
    if _建表錯誤:
        raise FileNotFoundError(_建表錯誤)

    cursor = _連線.cursor()
    try:
        result = cursor.execute(
            """
            SELECT
                鄉鎮市區,
                COUNT(DISTINCT 抓取時間) AS 快照數,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                      AND AvailableRentBikes IS NOT NULL
                      AND CAST(AvailableRentBikes AS INTEGER) = 0
                ) AS 空車站次,
                COUNT(*) FILTER (
                    WHERE CAST(ServiceStatus AS INTEGER) = 1
                      AND AvailableRentBikes IS NOT NULL
                ) AS 可計算站次
            FROM 歷史聯表
            WHERE date_trunc('hour', 抓取時間) = CAST(? AS TIMESTAMP)
            GROUP BY 鄉鎮市區
            ORDER BY 鄉鎮市區
            """,
            [小時],
        ).df()
    finally:
        cursor.close()

    if result.empty:
        return pd.DataFrame(columns=[
            "鄉鎮市區", "快照數", "空車站次", "可計算站次", "空車比例",
        ])

    result["空車比例"] = result["空車站次"] / result["可計算站次"]
    result["空車比例"] = result["空車比例"].where(result["可計算站次"] > 0)
    return result


def 所有鄉鎮() -> list[str]:
    """回傳對照表中的可選鄉鎮。"""
    _建立歷史表()
    if _建表錯誤:
        raise FileNotFoundError(_建表錯誤)
    cursor = _連線.cursor()
    try:
        rows = cursor.execute(
            "SELECT DISTINCT 鄉鎮市區 FROM 歷史聯表 "
            "WHERE 鄉鎮市區 IS NOT NULL ORDER BY 鄉鎮市區"
        ).fetchall()
    finally:
        cursor.close()
    return [str(row[0]) for row in rows if str(row[0]).strip()]
