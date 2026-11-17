# Oz Island

一座以《綠野仙蹤》為主題的 3D 學習小島。把講義丟進去，島上的四位主角會幫你整理成知識圖譜、回答問題、出考卷、排讀書時間。

每位主角都是一個 AI agent，你可以直接看到他們在思考、查資料、等你確認。

| 主角 | 他會做什麼 |
|---|---|
| **Scarecrow** | 把講義整理成翡翠城裡的知識圖譜，根據講義回答問題並附上出處 |
| **Lion** | 出選擇題、批改、保管錯題本 |
| **Tin Woodman** | 讀你的 Google 行事曆，幫你排行程（寫入前一定先問你） |
| **Wizard of Oz** | 召開長老會議：五種觀點討論你的問題，最後給出結論 |

全部在你自己的電腦上執行，只使用免費的 AI 服務。

---

## 需要準備的東西

- macOS，並安裝 [Docker Desktop](https://www.docker.com/products/docker-desktop/) 和 Python 3.11 以上
- [Groq](https://console.groq.com/) 的 API 金鑰（免費）
- [Google AI Studio](https://aistudio.google.com/) 的 Gemini API 金鑰（免費）
- （選用）Google 行事曆的憑證，要用 Tin Woodman 才需要，見下方

---

## 第一次設定

**1. 建立設定檔**

```bash
cp .env.example .env
```

**2. 打開 `.env`，填這三項**

```
POSTGRES_PASSWORD=自己取一個密碼
GROQ_API_KEY=你的 Groq 金鑰
GEMINI_API_KEY=你的 Gemini 金鑰
```

`DATABASE_URL` 那一行裡的 `change-me` 也要換成同一個密碼。

`.env` 不會進 git，金鑰只留在你的電腦上。

---

## 啟動

```bash
./start.sh
```

這個指令會啟動資料庫、後端和前端，然後自動打開瀏覽器。第一次執行會安裝套件，需要幾分鐘。

- 小島：<http://127.0.0.1:5500/>
- 按 `Ctrl+C` 關閉
- 連資料庫一起關掉：`./start.sh stop`（資料不會消失）

---

## 怎麼玩

1. **上傳講義**：進 Dorothy's House 點窗邊的 Tornado Bottle，選科目和檔案（PDF、DOCX、MD）。龍捲風會把講義捲進來，Scarecrow 整理好之後送進翡翠城。
2. **看知識圖譜**：點島中央的 Emerald City，點任何一個節點看說明和出處。
3. **問問題**：點 Scarecrow（或田邊的 Crow）輸入問題。回答結束後按「出處」，掃把會帶你飛到那個概念。
4. **考試**：進 Lion's Study Cave，點黑板一步一步出題，或直接對 Lion 說「出 3 題激勵理論」。答錯的題目會進地上那疊紅色的錯題本。
5. **排行程**：對 Tin Woodman 說「下週二晚上幫我排兩小時讀書」。他會把提議寫成信放進 Mailbox，你可以修改，按「允許」才會寫進行事曆。
6. **長老會議**：進翡翠城點 Wizard of Oz 或 Crystal Ball，輸入一個想討論的問題。
7. **看紀錄**：Dorothy's House 的牆上是工作日誌，書架上的捲軸是每位主角的對話紀錄。

---

## 連接 Google 行事曆（選用）

1. 到 [Google Cloud Console](https://console.cloud.google.com/) 建立專案，啟用 **Google Calendar API**。
2. 設定 OAuth 同意畫面，把自己的 Google 帳號加進「測試使用者」。
3. 建立 OAuth 用戶端 ID：類型選**網頁應用程式**，已授權的重新導向 URI 填
   `http://127.0.0.1:8000/api/auth/google/callback`
4. 下載 JSON，放到專案根目錄並命名為 `client_secret.json`。
5. 在 `.env` 填上：`GOOGLE_CLIENT_SECRET_FILE=./client_secret.json`
6. 重新啟動，到島上點 Tin Woodman's Cottage，按「連接 Google 行事曆」。

授權大約 7 天會過期，到時重新連接一次即可。

---

## 常見問題

**島民全部跑到 Dorothy 家門口喊 help!**
表示後端出錯了，對話框會顯示原因。最常見的是「Groq 額度暫時用完」：免費方案每分鐘的用量有限，等半分鐘再試。

**`./start.sh` 說 8000 埠已經有程式在用**
之前開的還沒關。執行 `./start.sh stop` 再啟動一次。

**畫面看起來是舊的**
按 `Cmd + Shift + R` 強制重新整理。

**上傳後一直在處理**
講義越長越久。免費額度有限，幾十頁的講義可能要好幾分鐘。

**直接雙擊 `index.html` 打不開**
一定要透過 `./start.sh` 啟動後，用 <http://127.0.0.1:5500/> 開啟。

---

## 給開發者

| 文件 | 內容 |
|---|---|
| [CLAUDE.md](CLAUDE.md) | 架構、各功能的做法、開發規則 |
| [docs/api.md](docs/api.md) | 所有 API 與 WebSocket 事件 |
| [docs/frontend-v7.md](docs/frontend-v7.md) | 角色、地點、互動流程 |
| [db/schema.sql](db/schema.sql) | 資料庫結構 |

後端的互動式 API 文件：<http://127.0.0.1:8000/docs>

執行測試（資料庫要在執行中）：

```bash
cd backend && .venv/bin/python -m pytest -q
```

**技術**：Python、FastAPI、PostgreSQL＋pgvector、NetworkX、Groq（gpt-oss）、Gemini Embedding、Three.js。

---

## 素材來源

- 故事與角色：L. Frank Baum《The Wonderful Wizard of Oz》（1900，公有領域）
- 部分 3D 模型：KayKit Medieval Hexagon Pack（CC0）
