# 離線測試

從儲存庫根目錄分兩組執行。以下使用 Linux amd64、Python 3.11.16 與兩個獨立的 Python 環境。先備妥依賴套件，測試時可斷網。測試採用合成資料、模擬連線與暫存目錄，不必提供任何正式密碼或掛載既有資料卷。

本版在兩個斷網容器中驗證，43 組 unittest 共 1,730 項，另有快取模組的 37 項 pytest，全數通過。實際測試使用預先下載且核對過雜湊的 wheel。以下安裝命令預設從套件索引取得依賴。

## 數值與通用工具

這組使用 [clean-runtime 的套件版本](../containers/clean-runtime/requirements.lock)。快取測試另外使用 pytest 7.4.4。匯入路徑指向共用模組，部分靜態測試需要將對應的 Dockerfile 與測試放在同一個暫存目錄。

```bash
python -m pip install --require-hashes --only-binary=:all: -r containers/clean-runtime/requirements.lock
deps=$(mktemp -d)
python -m pip install --only-binary=:all: --no-deps --require-hashes --target "$deps" -r docs/cache-test-requirements.txt
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
set -eu
export PYTHONPATH="$deps:$PWD/tools/model_replay:$PWD/tools/preprocessing_variants:$PWD/tools/full_features:$PWD/tools/temporal"
for d in tools/* tools/*/tests containers/*; do
  case "$d" in
    tools/cache_audit|tools/db_ingestion|tools/fundamental_store|tools/offline_ingestion|tools/provenance_audit*|tools/quote_capture*|tools/quote_receipts|tools/source_bundle|tools/verified_ingestion*|tools/revenue_json|tools/revenue_observation|tools/temporal_split_audit|tools/valuation_json) continue ;;
  esac
  ls "$d"/test*.py >/dev/null 2>&1 || continue
  echo "==== $d"
  python -m unittest discover -s "$d" -q
done
tmp=$(mktemp -d)
for d in revenue_json revenue_observation temporal_split_audit valuation_json; do
  echo "==== tools/$d"
  cp -r "tools/$d" "$tmp/$d"
  cp "containers/$(echo "$d" | tr _ -)/Dockerfile" "$tmp/$d/"
  python -m unittest discover -s "$tmp/$d" -q
done
python -m pytest -q -p no:cacheprovider tools/cache_audit
```

## 資料匯入與來源查核

切換到另一個獨立環境後執行。這組需要 psycopg2，部分測試會檢查解析器、容器設定和套件鎖檔。兩段範例都在系統暫存區建立測試副本，容器退出後可一併丟棄。

```bash
python -m pip install --require-hashes --only-binary=:all: -r containers/db-ingestion/requirements.lock
set -eu
for d in tools/db_ingestion tools/offline_ingestion tools/provenance_audit* tools/quote_capture* tools/source_bundle tools/verified_ingestion*; do
  echo "==== $d"
  (cd "$d" && python -m unittest discover -q)
done
echo "==== tools/quote_receipts"
PYTHONPATH="$PWD/tools/db_ingestion" python -m unittest discover -s tools/quote_receipts -q
echo "==== tools/fundamental_store"
tmp=$(mktemp -d)
cp -r tools/fundamental_store "$tmp/store"
for f in Dockerfile .env.example requirements.lock wheel-manifest.json; do
  cp "containers/fundamental-store/$f" "$tmp/store/"
done
cp containers/db-ingestion/Dockerfile "$tmp/store/Dockerfile-reference"
python -m unittest discover -s "$tmp/store" -q
```
