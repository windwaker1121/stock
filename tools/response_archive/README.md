# 嚴格單一文字封存解碼器（archive.py）

## 目的

舊版輔助程式以 `base64.b64encode(pickle.dumps(text_obj)).decode('utf-8')`
封存單一文字，並以 `pickle.loads` 還原。`pickle.loads` 可能執行任意程式碼，
本模組不呼叫一般 pickle unpickler，而是以 `base64` 與 `struct`
直接解析一個極小且固定的位元組文法，其他一律拒絕。[Python pickle說明](https://docs.python.org/3/library/pickle.html)


本模組不是 pickle 直譯器，也不支援任意 pickle 資料。實作中沒有使用
`pickle`、`pickletools`、`importlib`、`eval`、`exec`，也不會匯入模組、
查找全域名稱、呼叫物件或執行任何 opcode。模組不提供 CLI，也不做檔案或網路 I/O。

## API

```python
from archive import decode_legacy_string, ArchiveError

text = decode_legacy_string(data)  # data 必須剛好是內建 bytes
```

- `decode_legacy_string(data: bytes) -> str`
- `ArchiveError(ValueError)`：任何拒絕都會拋出此例外。
  - `.code` 是穩定的通用類別字串：
    `type`、`size`、`base64`、`protocol`、`frame`、`opcode`、`length`、
    `memo`、`terminator`、`utf8`。
  - 錯誤訊息只含類別，絕不回顯輸入內容，也不串接內部例外（`__cause__`
    與 `__context__` 皆為 `None`）。
  - 當格式錯誤的輸入同時違反多條規則時，不保證回報哪一個類別。

## 輸入與大小限制（固定，呼叫端不可調整）

| 項目 | 上限 |
| --- | --- |
| 編碼後輸入（base64 位元組） | 16 MiB（16 × 1024 × 1024） |
| base64 解碼後總長度 | 8 MiB + 32 位元組 |
| 文字 UTF-8 酬載 | 8 MiB |

- 輸入型別必須剛好是內建 `bytes`；`str`、`bytearray`、`memoryview`、
  `bytes` 子類別等一律以 `type` 拒絕。
- 宣告的文字長度若超過上限，會在切片或解碼**之前**就拒絕。

## 嚴格標準 base64

- 使用 `base64.b64decode(data, validate=True)`，並要求重新編碼結果與原始
  輸入**完全相同**。
- 因此會拒絕：任何空白或換行、缺少或多餘的 `=` 填充、填充位元非零、
  URL-safe 等替代字母表（`-`、`_`）以及任何非字母表字元。

## 唯一接受的位元組文法

以下以十六進位表示 opcode；整數皆為無號小端序（little-endian）。

### 協定 2 / 3

```
80 02|03
58 <uint32 長度 n> <n 位元組 UTF-8>    BINUNICODE
71 00                                  BINPUT，索引必須為 0
2E                                     STOP，且必須是輸入結尾
```

不允許 FRAME，也不允許其他 memo 索引或 opcode。

### 協定 4 / 5

```
80 04|05
[95 <uint64 長度 f>]                  可選的單一 FRAME
8C <uint8 n> | 58 <uint32 n> | 8D <uint64 n>
<n 位元組 UTF-8>
94                                     MEMOIZE
2E                                     STOP，且必須是輸入結尾
```

- 若有 FRAME，必須緊接在 PROTO 之後，且 `f` 必須恰好等於 9 位元組
  FRAME 標頭之後剩餘的全部位元組數（含 STOP）。不允許額外、巢狀或尾端 FRAME。
- 沒有 FRAME 的協定 4/5 也接受（`pickle.dumps` 對大型文字通常不加 FRAME）。
- 三種 Unicode opcode 皆接受，包括小型酬載使用 BINUNICODE8 的情況。

除上述元素外，不允許任何前綴、後綴、其他 opcode、其他物件、參照或 memo
索引。協定 0/1、以及任何其他編碼方式一律拒絕，而不是嘗試泛化支援。

## UTF-8 與文字保留

- 以嚴格 UTF-8 解碼；拒絕格式錯誤序列、過長編碼、超出 U+10FFFF 的值，
  以及以 UTF-8 編碼的孤立代理字元（pickle 本身以 `surrogatepass` 允許，
  但本 HTTP 文字契約不允許）。
- 文字原樣保留：空字串、BOM（U+FEFF）、各種換行（`\n`、`\r\n`、`\r`）、
  空白與 NUL 皆不做任何變更或正規化。

## 仍需獨立驗證內容

本解碼器只保證「位元組格式屬於上述狹窄子集，且為合法 UTF-8 文字」。
它**不**判斷文字內容是否適當、安全或符合預期格式。後續的 CSV／解析器等
仍必須對文字內容做獨立驗證（例如欄位、大小、編碼慣例、BOM 與 NUL 的處理）。

本模組不聲稱能處理任意 pickle 資料，也不聲稱涵蓋所有歷史封存資料；
不符合上述文法的封存資料會被拒絕，需另行評估處理方式。

## 測試

`test_archive.py` 使用標準函式庫 `unittest`。測試僅以 `pickle.dumps`
對內建值產生無害的測試資料（fixture），從不呼叫 `pickle.loads` 或
`Unpickler`，也不進行檔案或網路 I/O。

涵蓋範圍包括：協定 2–5、多種 Unicode／多位元組／BOM／換行／空字串／NUL、
8 MiB 上限與超限、BINUNICODE8 小型酬載、有無 FRAME、非標準 base64、
錯誤協定、截斷的數值標頭與文字、巨大宣告長度、FRAME 長度不足或過多、
錯誤 memo 索引、多餘 STOP 與尾端位元組、bytes/list/dict/int 等非文字酬載、
GLOBAL/STACK_GLOBAL/REDUCE/BUILD/PERSISTENT/BINGET 等 opcode、
格式錯誤 UTF-8 與代理字元，以及錯誤訊息不回顯輸入。

執行方式（於本目錄）：

```
python -m unittest test_archive
```

Claude Code 交付後，Codex 已在 Python 3.13.13／3.11.16 各執行50項測試，全部通過。另以六份真實封存回應、獨立 opcode 檢查器及965組差分案例驗收；證據與範圍（本機紀錄）。

解碼器不驗證資料來源或內容是否被改寫；呼叫端仍須核對固定 manifest 的 SHA-256。有效文字的任意改字仍可能符合格式，不能把格式驗證當作內容完整性驗證。
