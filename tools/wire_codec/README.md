# wire_encoding：報價 wire 編碼純函式契約

Profile：`quote-wire-codec/1`。單一檔案、僅用 Python 標準函式庫的純模組，不是框架，沒有 CLI、Dockerfile 或可覆寫設定。

> 狀態：本文與程式碼、測試由實作者撰寫，**尚未執行任何測試**；驗收由 Codex 以固定 Python 3.11.16 獨立進行。

## 公開 API

| 名稱 | 說明 |
|---|---|
| `PROFILE` | `'quote-wire-codec/1'` |
| `MAX_HEADER_CHARS` | `256` |
| `MAX_WIRE_BYTES` | `8 * 1024 * 1024` |
| `MAX_UTF8_BYTES` | `8 * 1024 * 1024` |
| `ContentType` | 不可變 namedtuple：`header mime charset codec` |
| `DecodedBody` | 不可變 namedtuple：`content_type wire_sha256 wire_bytes utf8_sha256 utf8_bytes utf8` |
| `WireEncodingError` | `Exception` 子類，固定屬性 `.stage`（`header`／`body`）與 `.code` |
| `parse_content_type(value)` | 回傳 `ContentType` 或拋 `WireEncodingError` |
| `normalize_body(wire, content_type_header)` | 回傳 `DecodedBody` 或拋 `WireEncodingError` |

上限固定，不提供任何覆寫。

### ContentType

- `header`：原始 Content-Type 字串，**逐字保留**（含前後空白與大小寫），為必填，不接受 null。
- `mime`：小寫，僅 `text/csv`、`application/csv`、`text/plain`、`application/octet-stream`。
- `charset`：`None`、`'utf-8'` 或 `'ms950'`。**只有 header 省略 charset 參數時才為 `None`**；不合法的 header 一律拒絕，沒有 null 後備。
- `codec`：`'utf-8'` 或 `'cp950'`。

### DecodedBody

`content_type` 為 `ContentType`；`wire_bytes`、`utf8_bytes` 為精確 `int`；`utf8` 為精確 `bytes`；兩個摘要為小寫 64 位 SHA-256 十六進位字串。不重複保存原始 wire bytes，呼叫端自行保留原始位元組。

此物件是資料，**不是信任憑證**。

## Content-Type 解析

- 型別須為精確 `str`（子類拒絕）；長度 1..256；字元僅限 ASCII 32..126 與 HTAB(9)。DEL、CR/LF、其他 C0、非 ASCII 一律拒絕。
- 允許前後 SP/HTAB；MIME 不分大小寫，須完全屬於上述四種。
- 至多一個分號與一個參數；空參數、尾端分號、額外參數、重複參數皆拒絕。
- 參數只接受 `charset`（名稱不分大小寫），`=` 兩側可有 SP/HTAB，值可用雙引號或不加引號；值本身不得含空白。不支援跳脫、單引號、註解、RFC 2231、未知參數。

### charset 對照表

| header 值（不分大小寫） | `charset` | `codec` |
|---|---|---|
| 省略 | `None` | `utf-8` |
| `utf-8`、`utf8` | `utf-8` | `utf-8` |
| `ms950`、`cp950` | `ms950` | `cp950` |
| `big5`、`950`、其他任何值 | 拒絕 | — |

`big5` 即使 Python 認得也不接受；不依輸入動態查詢 codec。

## 處理順序

1. 解析 header（型別 → 長度 → 字元 → MIME／參數 → charset）。
2. wire 須為精確 `bytes`（拒絕 `bytearray`、`memoryview`、子類）。
3. 非空。
4. `len(wire) <= MAX_WIRE_BYTES`。
5. 以選定 codec 嚴格解碼，再嚴格編成 UTF-8。
6. `len(utf8) <= MAX_UTF8_BYTES`（與 wire 上限獨立檢查）。
7. 對實際 wire 與 UTF-8 bytes 各自計算 SHA-256。

不做：UTF-8-sig／BOM 移除、strip、換行正規化、Unicode 正規化、自動偵測、fallback、replace／ignore。UTF-8 文字可含 NUL；本模組不做 CSV 語意，內容驗證留給後續 parser。

不要求 CP950 解碼後再編碼相等：存在多種有效位元組對應同一字元，例如 `a2cc` 與 `a451` 皆解為「十」，UTF-8 結果相同、wire 摘要不同；`a2cc` 重新編碼會得到 `a451`。兩者都必須接受，且不改寫 wire。

## 錯誤

`WireEncodingError.stage` 為 `header` 或 `body`；`.code` 為下列固定值之一：

| stage | code | 情況 |
|---|---|---|
| header | `header_type_invalid` | 非精確 `str` |
| header | `header_size_invalid` | 長度不在 1..256 |
| header | `header_character_invalid` | 含不允許字元 |
| header | `content_type_rejected` | MIME 不在名單，或參數結構不合 |
| header | `charset_rejected` | charset 值不在封閉詞彙 |
| body | `body_type_invalid` | 非精確 `bytes` |
| body | `body_empty` | 空 |
| body | `wire_too_large` | 超過 8 MiB |
| body | `decode_failed` | 嚴格解碼／編碼失敗 |
| body | `utf8_too_large` | UTF-8 超過 8 MiB（wire 可能仍在上限內） |

公開函式自行拋出的錯誤，其 `str`／`repr`／`args` 不含輸入資料或 header；解碼例外以 `from None` 丟棄，不傳遞例外文字或 traceback。

## 純度

無 I/O、日誌、網路、環境變數、檔案、程式載入、資料庫，亦不匯入專案其他模組。

## 不保證與限制

- 不證明來源真實性或時間點（PIT）；摘要只描述所給位元組。
- 若位元組在 UTF-8 與 CP950 下皆有效，宣告錯誤的 codec 無法被偵測；metadata 只反映 header 宣告。
- 不驗證 CSV 或 HTTP framing。

## 目前階段與後續

目前僅為純函式階段。未來 v2 擷取／audit 必須對本模組做雜湊 pin，保存 wire 與 UTF-8 兩個檔案，並驗證兩者與摘要、長度的綁定。

已保存的原始回應對已由 Codex 獨立驗證： TWSE 171473 → 178111 bytes、TPEX 1585197 → 1639674 bytes，與固定參考 UTF-8 bytes 完全相同。本目錄不內嵌實際來源檔，測試也不依賴外部路徑。

## 測試

`test_wire_encoding.py` 使用 `unittest` 與公開 API，不碰檔案系統、網路或主機私有檔案；涵蓋四種 MIME、大小寫／空白、別名、畸形 header、邊界、CP950 重複編碼、UTF-8 膨脹超限與錯誤不洩漏輸入。Codex已在固定Python3.11.16與主機3.13.13各執行20項，全通過、0跳過且無資源警告。

驗收證據（本機紀錄）包含兩份實際回應及額外拒絕案例。模組SHA固定後供未來v2使用，目前沒有新增擷取／audit／DB提交能力。
