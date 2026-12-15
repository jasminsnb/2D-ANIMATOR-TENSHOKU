# 東京 2D 動畫公司 作画職缺一覽

每週一、三、五自動檢查東京 2D 動畫公司的公開招募頁，用 Gemini 摘要動画・動検・二原/LO・原画・作監職缺的條件，發佈成可篩選的網頁（GitHub Pages）。

## 怎麼運作

1. 公司名單放在 Google 試算表的「公司名單」分頁（一個網址一列）。要新增公司或換網址，改那張表就好。
2. GitHub Actions（`.github/workflows/scrape.yml`）讀名單，抓每個網址：先用普通 HTTP，字太少或備註寫「需瀏覽器」時改用 Playwright。PDF 和疑似募集要項的圖片直接交給 Gemini 讀。
3. 頁面內容（去掉日期雜訊後）的雜湊沒變就不叫 Gemini，省額度。
4. Gemini 抽出的每筆職缺都附原文摘錄；摘錄在頁面原文找不到時，網頁上標「未驗證」。
5. 結果寫到 `docs/data/jobs.json` 並自動 commit，`docs/index.html` 讀它顯示。

## 設定

- 試算表要設成「知道連結的任何人都能檢視」。
- Repo 的 Settings → Secrets and variables → Actions 加 `GEMINI_API_KEY`。
- Settings → Pages：Source 選 `Deploy from a branch`，Branch 選 `main`、資料夾 `/docs`。
- 可選環境變數：`GEMINI_MODEL`（預設 `gemini-flash-latest`）、`GEMINI_GAP`（每次呼叫間隔秒數，預設 6）。

## 本機測試

```
pip install -r requirements.txt
python -m playwright install chromium
SHEET_CSV=名單.csv GEMINI_API_KEY=... python src/main.py
```

資料只收公開網頁上的事實，可能有誤或過期，應徵前請打開原頁確認。
