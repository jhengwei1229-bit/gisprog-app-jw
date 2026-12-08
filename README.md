---
title: 屏東縣 YouBike 即時監控
emoji: 🚲
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
license: mit
---

# 屏東縣 YouBike 即時監控

> 上面 `---` 之間的設定是給 HuggingFace Spaces 讀的（W5 部署時使用），請保留。

以地圖監看屏東縣 YouBike 站點與可租車況，並依鄉鎮市區查看站點統計。

## 功能

- 依鄉鎮市區篩選地圖、統計、圖表與站點資料表。
- 點選地圖站點或圖表長條，查看站名、可租車數、可還車位與站點容量。
- 顯示正常、空車、滿站及暫停營運的站數；空車與滿站比例以營運中的站為分母。
- 頁面每 60 秒重新檢查共用快取；車況快取 10 分鐘，站點座標快取 24 小時。

## 資料來源

| 項目 | 內容 |
|---|---|
| 提供者 | [運輸資料流通服務平臺（TDX）](https://tdx.transportdata.tw/) |
| 資料 | 屏東縣 YouBike 站點位置（Station）與即時車位（Availability） |
| API | `https://tdx.transportdata.tw/api/basic/v2/Bike/{Station,Availability}/City/PingtungCounty` |
| 欄位 | 使用 `$select` 僅取得地圖、車況及狀態統計所需欄位；請求 gzip 壓縮 |
| 隨附快照時間 | 車況：2026-11-10 07:59:56；站點：2026-11-19 22:12:47（台灣時間） |
| 隨附快照筆數 | 車況 207 筆；站點 234 筆，存於 `data/snapshot/` |
| StationUID 合併結果 | 配對 207 站；27 個站點沒有車況資料；0 個車況站點找不到站點資料 |
| 使用條件 | 依 TDX 平臺及各資料集頁面公布的授權與使用條款 |

快照時間是檔案內的 TDX 更新時間，不代表目前即時狀態。合併以 `StationUID` 為鍵；27 個未配對項目是站點快照有資料、車況快照沒有對應紀錄，不代表缺少座標或站點停用。站點座標另以期中作品的 CSV 站點清冊補入站點編號，並以隨附鄉鎮界線圖層配對鄉鎮。

## 快照與即時模式

- 預設快照模式：`TDX_MODE` 未設為 `live` 時，只讀取 `data/snapshot/`，不呼叫 TDX API，適合 Codespaces 開發與展示。
- 即時模式：在執行環境將 `TDX_MODE` 設為 `live`，並以環境變數設定 `TDX_CLIENT_ID`、`TDX_CLIENT_SECRET`。不要將金鑰寫入程式碼或提交到版本控制。
- 即時車況 10 分鐘內共用同一份快取；站點資料 24 小時才更新一次。頁面計時器每 60 秒只重新讀取快取，不代表每分鐘都呼叫 API。
- API 更新失敗時保留最後成功資料並顯示錯誤及資料時間；兩分鐘後才重試。若首次載入失敗，改用隨附快照並標示目前不是即時資料。

## 每月點數估算

以下是單一 Render instance 的估算，不是實際帳戶帳單：

- 一個月以 30 天計算，單一 Render instance 每天喚醒 1 次（共 30 次/月），全站每天連續觀看 8 小時；這是所有使用者合計的觀看時段，每天其餘時間不呼叫資料 API。
- 假設只有一個 instance、沒有額外重啟或擴增副本；呼叫數只計 Station 與 Availability 資料請求，不含 OAuth token、401 重試或 API 失敗後的重試。
- 8 小時觀看期間，車況每 10 分鐘最多更新一次：48 次/日，30 日共 1,440 次 Availability 呼叫。
- 假設每天喚醒後站點快取尚未建立或已超過 24 小時：1 次/日，30 日共 30 次 Station 呼叫。若 Render 不重啟且快取跨日仍有效，實際次數會更少。
- 傳輸量估算以隨附 gzip 快照檔案大小代替即時回應大小：Availability 為 2,809 bytes/次；Station 為 11,499 bytes/次。實際 API 回應大小會變動。

| 資料 | 月呼叫次數 | gzip 傳輸量估算 | 點數 |
|---|---:|---:|---|
| 車況（Availability） | 1,440 | 2,809 × 1,440 = 4,044,960 bytes（約 4.045 MB） | 待用量規則核實 |
| 站點（Station） | 30 | 11,499 × 30 = 344,970 bytes（約 0.345 MB） | 待用量規則核實 |

依專案的 [TDX 額度規則](AGENTS.md)，基礎會員每月額度為 3 點；這是可用額度，不代表此 App 的實際點數消耗。缺少可引用的 TDX 點數換算資料（例如每次 API 呼叫或每 GB 傳輸量扣幾點、是否按請求取整），因此不能可靠地把上表的呼叫量或 bytes 換算成點數。實際扣點請以 TDX 會員中心的用量紀錄核對；上表的 gzip 檔案大小也只是估算代理值，不是即時 API 的實際傳輸紀錄。

## 在 Codespaces 執行

在專案根目錄執行：

```bash
solara run app.py
```

Codespaces 預設使用快照模式，Solara 開發伺服器使用 8765 埠。Render 容器會使用平台提供的 `PORT`，未提供時使用 7860 埠。

## 授權

- **程式碼**：MIT License，詳見 [`LICENSE`](LICENSE)。
- **資料**：TDX API 回應與快照不適用程式碼的 MIT 授權；請依 TDX 平臺及資料集頁面的授權條款使用並標示來源。
