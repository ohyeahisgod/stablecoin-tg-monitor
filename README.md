# 穩定幣價格異動監控系統 (Telegram 頻道推播版)

部署於 `test1` 雲端環境的多源穩定幣脫鉤（Depeg）即時監控服務。

## 監控幣種與多源交叉驗證

- **監控主流美元穩定幣**：`USDT`、`USDC`、`DAI`、`USDS`、`FDUSD`、`PYUSD`
- **4 大獨立報價源聚合中位數**：
  1. **DefiLlama**（鏈上 DEX + CEX 流動性加權價格）
  2. **Kraken**（真實美元法幣現貨買賣盤中價 `USD` Orderbook）
  3. **Binance Spot**（即時買賣盤中價，自動透過法幣錨定換算真實 USD 價值）
  4. **CoinGecko**（全市場聚合匯率，內建智慧快取避免觸發頻率限制）
- **防假警報機制**：
  - 需至少 **2 個獨立報價源**同時超標且中位價超標才判定脫鉤（單一交易所插針或 API 異常不會誤報）。
  - 需連續 **2 次輪詢（約 1 分鐘）**確認超標才推播。
  - 內建**遲滯區間（Hysteresis）**：超過 `±0.5%` 發送警告、超過 `±1.0%` 發送嚴重警報；回到 `±0.35%` 內才會發送「✅ 恢復錨定通知」，避免在門檻邊緣反覆洗版。

## 常用管理指令

在 `/home/antigravity/stablecoin-monitor` 目錄下執行：

```bash
# 1. 查看目前背景程序狀態與各幣種即時多源匯率
python3 ctl.py status

# 2. 綁定 Telegram Bot Token 與目標頻道 ID（會立即發送一則測試總覽驗證權限，背景程序自動熱載入）
python3 ctl.py set-telegram "<你的_BOT_TOKEN>" "<你的頻道_ID_如_@mychannel_或_-100xxxx>"

# 3. 立即手動推播一則即時匯率總覽到 TG 頻道
python3 ctl.py push-summary

# 4. 發送一則模擬脫鉤警報測試排版
python3 ctl.py simulate-alert
```
