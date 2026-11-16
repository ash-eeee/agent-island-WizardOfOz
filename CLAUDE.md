# CLAUDE.md — Oz Island 開發說明

> 給負責寫程式的 AI 讀的說明。開始任何工作前先讀完這份文件，再讀 `docs/api.md` 和 `db/schema.sql`。
> 作者：陳少畇（中央大學 資管三）。用途：生成式 AI 課程期末專題，之後延伸為個人作品集。

---

## 0. 最重要的規則（違反任何一條都要停下來）

1. **前端 v7 是作者設計好的模型，不可以私自修改。** 包括畫面、場景配置、角色外型、動畫、互動流程、文字、命名。
2. 後端和 v7 有任何**衝突或對不上**的地方（缺少的介面、資料格式不同、流程不一致、v7 有但規格沒寫的功能），**先停下來列出衝突，詢問作者**，不要自行決定、不要自行改 v7 或改規格。
3. 前端只允許做一件事：**把 v7 裡的假資料和假函式換成呼叫後端 API 與 WebSocket**（見第 7 節）。這也要先列出打算更動的位置，經作者同意後才改。
4. `docs/api.md` 是前後端的合約，`db/schema.sql` 是資料庫結構。要改這兩份，先問作者。
5. 不做第 10 節「不做的事」裡的任何功能。
6. 任何 API 金鑰都不能出現在前端或 git 裡。
7. 不確定的時候問，不要猜。

---

## 1. 專案是什麼

一座以《綠野仙蹤》**原著小說**（1900，公有領域）為主題的 3D 童話島嶼。島上四位主角都是 AI agent，各自負責不同功能；島中央的翡翠城是一顆「大腦」——用使用者上傳的講義建成的知識圖譜（GraphRAG）。

靈感來自 agent office 類型的專案（agent-office-3d、Pixel Agents）：把 AI agent 做成看得到的角色，可以看到他們正在思考、使用工具、等你確認。

**核心原則**
- 只有使用者發問時才呼叫 AI；閒置動畫、小島民台詞都是寫死的，不花 token
- 只用免費方案
- 寫入外部資料（行事曆）前一定要使用者確認
- AI 回答一定附出處
- 只在本機執行，不部署

角色外型、場景細節見另附的角色規劃文件；畫面與互動以 v7 模型為準。

---

## 2. 角色、地點與功能

**命名規則**：角色名、地點名用英文；說明與對話用中文。

| 角色／物件 | agent_id | 位置 | 功能 |
|---|---|---|---|
| Scarecrow | `scarecrow` | Cornfield；點他或點 Crow 都能發問 | 建大腦、RAG 問答（附出處） |
| Lion | `lion` | 島上與 Lion's Study Cave | 出題、批改、錯題本 |
| Tin Woodman | `tin` | Tin Woodman's Cottage | Google 行事曆：讀取、提出新增／修改／刪除 |
| Wizard of Oz | `wizard` | Emerald City 王座；點他或點 Crystal Ball | 長老會議（多觀點討論） |
| Mailbox | — | Tin Woodman's Cottage 旁 | 待確認佇列 |
| Dorothy's House | — | 起點 | 工作日誌（全島時間軸）、四位主角的對話捲軸、上傳入口 |
| Tornado＋黃磚路 | — | — | 上傳動畫：紙張位置代表處理進度 |
| Emerald City | — | 島中央 | 知識圖譜，節點**依科目上色** |
| Dorothy | — | — | 使用者的分身，純前端 |
| Toto | — | — | 點了只會 Woof，純前端 |
| 小島民（npc） | — | — | 寫死的台詞，純前端，不接後端 |
| Northern Meadow | — | — | 保留地，無功能 |

**四位主角都是直接點擊就能問答**；Crow 和 Crystal Ball 是 Scarecrow 與 Wizard 的另一個入口，打同一組 API。

---

## 3. 技術選型（已定案，不要更換）

| 項目 | 決定 | 原因 |
|---|---|---|
| 後端 | **Python＋FastAPI** | 選 Python 而非 Node.js：Python 的 PDF 解析較好，且本專案以 AI agent 與資料處理為主 |
| 通訊 | REST（動作）＋**一條** WebSocket（所有即時資料） | 不另外用 SSE |
| 資料庫 | **PostgreSQL 16（Docker）**，**直接寫 SQL**，不用 ORM | 作者指定 |
| 向量 | **pgvector**，768 維，HNSW＋cosine | 向量與資料表放在一起，可一條 SQL 篩選 |
| 關鍵字檢索 | **pg_trgm** | PostgreSQL 內建全文搜尋不會切中文詞 |
| 圖譜運算 | **NetworkX**（資料存在 PostgreSQL，需要時載入記憶體計算） | — |
| 角色設定 | **YAML** | 專案不需要高頻讀取，沒有帳號、訂單、貼文、交易紀錄，只是少量參數清單 |
| 生成模型 | **Groq**：主要工作 `openai/gpt-oss-120b`；抽概念 `openai/gpt-oss-20b` | 免費方案 |
| Embedding | **Gemini `gemini-embedding-001`**，`output_dimensionality=768` | pgvector 索引上限 2000 維 |
| Agent | **AISuite** | 作者指定 |
| 前端 | Three.js（v7） | 不可更動 |

**建議套件**：`fastapi`、`uvicorn[standard]`、`psycopg[binary,pool]`（psycopg 3）、`pgvector`、`networkx`、`aisuite`、`groq`、`google-genai`、`pymupdf`、`python-docx`、`google-api-python-client`、`google-auth-oauthlib`、`pyyaml`、`python-dotenv`、`python-multipart`、`pydantic-settings`、`pytest`。
模型 id、AISuite 的 provider 寫法（例如 `groq:openai/gpt-oss-120b`）以官方文件為準，**實際確認後再寫**。

---

## 4. 專案結構

```
oz-island/
├─ CLAUDE.md
├─ docker-compose.yml        # postgres（pgvector/pgvector:pg16），只綁 127.0.0.1
├─ .env.example              # 所有設定的範本，不含真實金鑰
├─ .gitignore                # 必須包含 .env、uploads/、token 檔
├─ db/schema.sql
├─ docs/api.md
├─ frontend/                 # v7，不可更動（見第 0 節）
├─ uploads/                  # 上傳的原始檔
└─ backend/
   ├─ app/
   │  ├─ main.py             # FastAPI app、CORS、路由、/ws
   │  ├─ config.py           # 從環境變數讀設定
   │  ├─ db.py               # psycopg 連線池、查詢輔助函式
   │  ├─ events.py           # WebSocket 廣播（單一 event bus）
   │  ├─ errors.py           # 統一錯誤格式＋送出 error 事件
   │  ├─ routers/            # subjects, documents, brain, agents, quizzes, calendar, approvals, council, logs, eval
   │  ├─ services/
   │  │  ├─ ingest.py        # 上傳處理管線
   │  │  ├─ parsing.py       # PDF / DOCX / MD 依標題切段
   │  │  ├─ embedding.py     # Gemini
   │  │  ├─ extraction.py    # 抽概念與關係、合併
   │  │  ├─ retrieval.py     # 混合檢索
   │  │  ├─ graph.py         # NetworkX
   │  │  ├─ quiz.py
   │  │  ├─ calendar.py
   │  │  ├─ council.py
   │  │  └─ llm.py           # AISuite 包裝、重試、token 計數
   │  ├─ agents/
   │  │  ├─ loop.py          # agent 迴圈
   │  │  └─ tools.py         # 各角色的工具
   │  └─ prompts/            # 所有 prompt 都是獨立的 .md 檔，不寫死在程式裡
   ├─ config/agents.yaml     # 四位主角的個性、system prompt 路徑、可用工具、模型
   ├─ scripts/               # 初始化資料庫、匯入評估題
   └─ tests/
```

---

## 5. 執行環境與資安

- `docker compose up -d` 啟動 PostgreSQL；首次啟動自動執行 `db/schema.sql`
- 後端：`uvicorn app.main:app --host 127.0.0.1 --port 8000`
- 所有設定從環境變數讀：`DATABASE_URL`、`GROQ_API_KEY`、`GEMINI_API_KEY`、`GOOGLE_CLIENT_SECRET_FILE`、`FRONTEND_ORIGIN`、`UPLOAD_DIR`。之後若要部署，不需要改程式
- 後端與資料庫**只綁 127.0.0.1**
- CORS 只允許 `FRONTEND_ORIGIN`
- 金鑰只存在 `.env`；Google token 存在 `oauth_tokens` 資料表
- 不做登入

---

## 6. 後端功能：怎麼寫

### 6.1 WebSocket 與事件
- 單一端點 `/ws`，後端單向推送，事件格式與種類見 `docs/api.md`
- 寫一個 `events.py`：所有模組都呼叫 `emit(type, data)`，由它廣播給所有連線
- 每次寫入 `run_steps` 的同時送出 `log.append`；狀態改變時送出 `agent.status`

### 6.2 上傳處理管線（`services/ingest.py`）
在背景執行，每進入一個階段就更新 `documents.stage` 並送出 `document.progress`：

1. **uploaded**：計算 SHA-256，hash 重複就回 409；存檔到 `UPLOAD_DIR`
2. **parsing**：依格式解析
   - PDF（PyMuPDF）：依字體大小、粗體判斷標題層級，記錄頁碼
   - DOCX（python-docx）：依段落樣式 Heading 1/2/3 判斷
   - MD：依 `#` 標題判斷
3. **chunking**：**依標題切段**，`heading` 存標題路徑；段落太長時在同一標題下再依段落切開（上限約 800 token）
4. **embedding**：Gemini `gemini-embedding-001`，`task_type=RETRIEVAL_DOCUMENT`，768 維，批次送出
5. **extracting**：每段用 `gpt-oss-20b` 抽概念與關係（prompt 見 6.3）
6. **done**；任何一步失敗 → `failed`，存 `error`，送出 `error` 事件

Scarecrow 是負責整理講義的角色：處理期間送出 `agent.status`（agent=scarecrow），並寫工作日誌。

### 6.3 抽概念與合併（`services/extraction.py`）
- **自己寫 prompt，不使用 LightRAG、GraphRAG 套件**。prompt 存在 `prompts/extract_concepts.md`
- 要求 LLM 只輸出 JSON：
  ```json
  {"concepts": [{"name": "...", "parent": "上層主題或 null", "description": "..."}],
   "relations": [{"source": "...", "target": "...", "type": "..."}]}
  ```
- JSON 解析失敗就重試一次，再失敗就跳過該段並記錄
- **合併規則**：
  - 同一科目內 `normalized_name` 相同 → 視為同一概念
  - 重複或非常接近的概念 → **合併到較大的上層主題**（設定 `parent_id`）
  - 上下層關係也要能在圖上畫成連線
- 每個概念寫入 `concept_mentions`，記錄出現在哪些段落

### 6.4 混合檢索（`services/retrieval.py`）
三種方式各取 top-k（預設 10），**權重平分**，用 **RRF（k=60）** 合併：
1. **向量**：問題用 `task_type=RETRIEVAL_QUERY` 轉向量，pgvector cosine 搜尋，可依科目篩選
2. **關鍵字**：pg_trgm 相似度
3. **圖譜**：找出與問題相關的概念，用 NetworkX 取相鄰概念，再透過 `concept_mentions` 找到段落

回傳段落時一併回傳出處：`chunk_id`、`concept_id`、文件名、頁碼。

### 6.5 Agent 迴圈（`agents/loop.py`）
- 用 **AISuite** 呼叫 Groq，並使用 tool calling
- **自己寫迴圈**，不要用 AISuite 自動執行工具的模式，因為每一步都要送出狀態、寫工作日誌、可能要暫停等確認
- **最多 6 步**；超過就停止，回覆「我做不到」，`agent_runs.status=step_limit`
- 每一步：
  - 呼叫模型前 → `agent.status: thinking`
  - 執行工具時 → `agent.status: tool`（附 tool 名稱）＋寫 `run_steps`
  - 最後回答 → 逐字送出 `message.delta`，結束送出 `message.done`（附 sources），然後 `agent.status: done`
- 給模型的對話歷史：**最近 10 則**
- 同一角色同時只能跑一個工作，否則回 409 `AGENT_BUSY`
- `call_lion` 這類互相呼叫：建立子 run，`parent_run_id` 指向原本的 run
- **串流**：先確認 AISuite 對 Groq 是否支援串流。**不支援就停下來告訴作者**，由作者決定怎麼處理

**各角色的工具**（設定在 `config/agents.yaml`）

| agent | 工具 | 說明 |
|---|---|---|
| scarecrow | `search_brain(query, subject_id?)`、`get_concept(concept_id)` | RAG 問答 |
| lion | `search_brain`、`make_quiz(subject_id, instruction, num_questions)`、`get_wrong_book(subject_id?)` | 在對話裡說「出 5 題」也走 quiz 服務 |
| tin | `search_brain`、`calendar_list(month)`、`calendar_propose(action, event, google_event_id?)`、`call_lion(instruction)` | `calendar_propose` **只會建立信件，不會寫入 Google** |
| wizard | — | 不走 agent 迴圈，走固定的會議流程（6.8） |

### 6.6 出題（`services/quiz.py`）
- **只有選擇題**（A–D）
- 流程與狀態：`scoping` → 使用者確認範圍與題數 → `generating` → `ready` → 交卷 → `graded`
  1. scoping：依科目與指令檢索，用 `gpt-oss-120b` 提出概念範圍
  2. generating：依模板出題，每題要有答案、解析、出處 `source_chunk_id`、考的概念
  3. ready：回傳考卷時**不含答案和解析**
  4. 交卷：**整份交卷**，直接比對答案批改，**不呼叫 AI**；分數＝答對題數 ÷ 總題數 × 100
- 題目模板存在 `prompts/quiz_template.md`。作者之後會提供正式模板，先使用下面的暫用模板：
  ```markdown
  ## 第 {n} 題
  {題目}
  (A) {選項}
  (B) {選項}
  (C) {選項}
  (D) {選項}
  答案：{A/B/C/D}
  解析：{為什麼是這個答案，其他選項錯在哪}
  出處：{文件名稱} 第 {頁} 頁
  考的概念：{概念名稱}
  ```
- **錯題本**：
  - 曾答錯的題目出現在錯題本（資料庫 view `wrong_book`）
  - 點錯題本可以**重做之前答錯的原題**，不改寫題目（`kind=retry`，用 `quiz_items` 重用原題）
  - 重做答對後**保留在錯題本**，標示 `corrected`
- **沒有熟練度功能**

### 6.7 行事曆與信箱（`services/calendar.py`）
- Google OAuth（本機應用程式流程），scope 只要 calendar events
- **讀取**：當月的行程，給 Tin Woodman's Cottage 的月曆顯示（直接呼叫 Google API，0 token）
- **新增、修改、刪除一律要確認**：
  1. Tin 呼叫 `calendar_propose` → 建立 `approvals`（pending）→ 送出 `approval.created` → Tin 的 `agent.status: waiting`
  2. 使用者可以在信件上**手動修改內容**（`PATCH`，存在 `final`）
  3. 允許 → 用 `final`（沒改過就用 `proposed`）寫入 Google → `approved` → Tin `done`
  4. 拒絕 → `rejected`，**流程結束，不重新提議** → Tin `idle`
- 不做本週提醒

### 6.8 長老會議（`services/council.py`）
參考 aiwithremy/claude-skills-llm-council 的方法：
1. 整理問題（framed_question）
2. **5 位顧問各自回答**：contrarian、first_principles、expansionist、outsider、executor。每位 150–300 字，prompt 各存一個檔案
3. **合併互評：只呼叫 1 次**，一次看完 5 個匿名答案（隨機對應 A–E），指出最強的、盲點最大的、大家漏掉的
4. **主席整合**：共識、分歧、盲點、建議、第一步，存成 `verdict` JSON

合計 **7 次** Groq 呼叫。依序送出 `council.turn`（前端依 advisor 切換巫師形態，對應表見 `docs/api.md`），最後送出 `council.done`。Groq 回 429 時等待後自動重試。

### 6.9 錯誤處理
- Groq、Gemini、Google 失敗：先自動重試（指數退避，最多 3 次）
- 最後仍失敗：回傳統一錯誤格式，**並送出 WebSocket `error` 事件**（前端播放島民聚集到 Dorothy 家門口喊 help! 的動畫）
- agent run 標成 `failed`，寫一筆 kind=error 的工作日誌

### 6.10 RAG 評估
- 作者會準備約 **25 題**，存在 `eval_questions`（問題＋正確的段落 id）
- `POST /api/eval/run`：對每題跑檢索，計算 hit rate@k 與 MRR，存進 `eval_runs`
- 提供腳本可以從 CSV 匯入評估題

---

## 7. 和前端 v7 結合

v7 是單一 HTML 檔，用 Three.js 畫出整座島。所有功能目前都是**假資料**。結合時**只替換資料來源**，不改畫面與互動。

**v7 裡要換掉的假資料與假函式**（實際名稱以檔案為準，動手前先逐一確認並列給作者看）：

| v7 裡的東西 | 換成 |
|---|---|
| `HIST`（各角色對話紀錄） | `GET /api/agents/{id}/conversations`、`GET /api/conversations/{id}/messages` |
| `LOG`（工作日誌） | `GET /api/logs`＋WebSocket `log.append` |
| `SUBJ`（科目） | `GET /api/subjects` |
| `FILES`（圖書館書架） | `GET /api/documents`＋`document.progress` |
| `QB`、出題流程 | `/api/quizzes` 系列 |
| `WRONG`（錯題本） | `GET /api/wrong-book`、`POST /api/wrong-book/retry` |
| `answerFor()`、`scareAsk()`、`stream()` 的假回答 | `POST /api/agents/{id}/messages`＋`message.delta` / `message.done` |
| 長老會議的假台詞 | `POST /api/council`＋`council.turn` / `council.done` |
| 信箱、月曆的假資料 | `/api/approvals`、`/api/calendar/events` |
| 翡翠城寫死的概念節點 | `GET /api/brain/graph`、`GET /api/brain/concepts/{id}` |
| 角色狀態的示範動畫 | WebSocket `agent.status` |
| 出處按鈕與掃把 | `message.done` 的 sources＋`GET /api/chunks/{id}` |

**對照時要特別檢查、有衝突就回報作者的地方**：
- v7 的狀態名稱、事件時機是否和 `agent.status` 的五種 state 一致
- 翡翠城節點目前的上色方式是否已改成依科目
- 上傳面板的欄位（科目、新科目、檔案）是否和 `POST /api/documents` 一致
- 出題流程的步驟（選科目、指令、確認範圍、題數、作答、交卷）是否和 quiz API 一致
- 信箱是否有「手動修改」的欄位
- Toto 是否只有 Woof
- v7 有、但規格沒寫的任何功能

v7 目前用舊版 Three.js（r128）、模型以 base64 內嵌在 HTML 裡。**要不要拆成正式的前端專案、要不要升級 Three.js，都要先問作者。**

---

## 8. 開發順序

每完成一步就讓作者測試，確認後再進下一步，並 commit。

1. 骨架：docker-compose、schema、FastAPI、設定、`/api/health`、WebSocket event bus
2. 科目與上傳管線（解析、切段、embedding、抽概念、合併、進度事件）
3. 大腦 API（graph、concept、chunk）
4. 混合檢索＋Scarecrow 問答（agent 迴圈第一版、串流、出處、對話紀錄、工作日誌）
5. 出題、交卷、錯題本、錯題重做
6. Google 授權、月曆、Tin Woodman、信箱確認流程、`call_lion`
7. 長老會議
8. 錯誤處理與 help! 事件
9. RAG 評估
10. 和 v7 結合（先列出要改的位置，作者同意後才改）

每個 service 都要有 pytest 測試；呼叫 Groq、Gemini、Google 的部分在測試中用假物件替代。

---

## 9. 寫程式的規範

- SQL 一律用參數化查詢，不要用字串拼接
- prompt 一律放在 `prompts/`，不寫死在程式裡
- 程式註解、工作日誌文字用中文；變數、函式、API 用英文
- 每次 commit 只做一件事
- 新增套件前先說明原因

---

## 10. 不做的事

- 部署到網站、登入、帳號系統
- 熟練度與依熟練度上色
- Toto 的提醒或待辦（只會 Woof）
- 本週行事曆提醒
- 小島民的 AI 對話（他們的對話是前端寫死的選項式劇情）
- 股票分析、Notion 連結、Genie、把 AI 換成 Claude Code、雲端部署、AI 生成角色頭像（之後的個人版才考慮）
- 非選擇題、AI 批改
