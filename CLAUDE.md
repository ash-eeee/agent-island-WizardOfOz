# CLAUDE.md — Oz Island 開發說明

> 給負責寫程式的 AI 讀的說明。開始任何工作前先讀完這份文件，再讀 `docs/api.md` 和 `db/schema.sql`。
> 作者：陳少畇（中央大學 資管三）。用途：生成式 AI 課程期末專題，之後延伸為個人作品集。
> 怎麼安裝與啟動見 `README.md`。

---

## 0. 最重要的規則（違反任何一條都要停下來）

1. **前端的畫面是作者設計好的，不可以私自修改。** 包括場景配置、角色外型、動畫、互動流程、文字、命名。
2. 前端只允許改一個地方：`frontend/index.html` 裡的「**後端串接**」區塊（資料來源、API 呼叫、WebSocket）。要動這個區塊以外的任何一行，先列出位置，經作者同意後才改。
3. 後端和前端有任何**衝突或對不上**的地方（缺少的介面、資料格式不同、流程不一致），**先停下來列出衝突，詢問作者**，不要自行決定。
4. `docs/api.md` 是前後端的合約，`db/schema.sql` 是資料庫結構。要改這兩份，先問作者。
5. 不做第 9 節「不做的事」裡的任何功能。
6. 任何 API 金鑰都不能出現在前端或 git 裡。
7. 不確定的時候問，不要猜。
8. 改完要讓作者測試，**作者說可以才 commit**；每次 commit 只做一件事。

---

## 1. 專案是什麼

一座以《綠野仙蹤》**原著小說**（1900，公有領域）為主題的 3D 童話島嶼。島上四位主角都是 AI agent，各自負責不同功能；島中央的翡翠城是一顆「大腦」——用使用者上傳的講義建成的知識圖譜（GraphRAG）。

靈感來自 agent office 類型的專案：把 AI agent 做成看得到的角色，可以看到他們正在思考、使用工具、等你確認。

**核心原則**
- 只有使用者發問時才呼叫 AI；閒置動畫、小島民台詞都是寫死的，不花 token
- 只用免費方案
- 寫入外部資料（行事曆）前一定要使用者確認
- AI 回答一定附出處
- 只在本機執行，不部署

角色外型、場景細節見 `docs/frontend-v7.md`。

---

## 2. 角色、地點與功能

**命名規則**：角色名、地點名用英文；說明與對話用中文。

| 角色／物件 | agent_id | 位置 | 功能 |
|---|---|---|---|
| Scarecrow | `scarecrow` | Cornfield；點他或點 Crow 都能發問 | 整理講義建大腦、RAG 問答（附出處） |
| Lion | `lion` | 島上與 Lion's Study Cave | 出題、批改、錯題本 |
| Tin Woodman | `tin` | Tin Woodman's Cottage | Google 行事曆：讀取、提出新增／修改／刪除 |
| Wizard of Oz | `wizard` | Emerald City 王座；點他或點 Crystal Ball | 長老會議（多觀點討論） |
| Mailbox | — | Tin Woodman's Cottage 旁 | 待確認的信件佇列 |
| Dorothy's House | — | 起點 | 工作日誌、四位主角的對話捲軸、上傳入口 |
| Tornado＋黃磚路 | — | — | 上傳動畫：紙張位置代表處理進度 |
| Emerald City | — | 島中央 | 知識圖譜，節點依科目上色，**只顯示最外層的主題** |
| Dorothy、Toto、小島民 | — | — | 純前端，不接後端。Toto 只會 Woof |
| Northern Meadow | — | — | 保留地，無功能 |

---

## 3. 技術選型（已定案，不要更換）

| 項目 | 決定 |
|---|---|
| 後端 | Python＋FastAPI |
| 通訊 | REST（動作）＋**一條** WebSocket `/ws`（所有即時資料，後端單向推送） |
| 資料庫 | PostgreSQL 16（Docker），**直接寫 SQL**，不用 ORM（psycopg 3） |
| 向量 | pgvector，768 維，HNSW＋cosine |
| 關鍵字檢索 | pg_trgm（`word_similarity`，中文可用） |
| 圖譜運算 | NetworkX（資料存在 PostgreSQL，需要時載入計算） |
| 角色設定 | YAML（`backend/config/agents.yaml`） |
| 生成模型 | Groq：主要工作 `openai/gpt-oss-120b`；抽概念 `openai/gpt-oss-20b` |
| Embedding | Gemini `gemini-embedding-001`，`output_dimensionality=768` |
| 前端 | 單一 HTML 檔，Three.js r128，模型以 base64 內嵌。要不要拆檔、要不要升級，先問作者 |

**呼叫模型的兩條路**（都包在 `services/llm.py`）
- `llm.chat()`：不串流，經 **AISuite**（寫法 `groq:openai/gpt-oss-120b`）。用於抽概念、擬範圍、出題、主席結論。
- `llm.stream_chat()`：串流，直接用 **groq 官方套件**，因為 AISuite 的 Groq provider 沒有實作串流。用於 agent 迴圈和長老會議的發言。

**gpt-oss 是推理模型，一定要注意**
- 推理用掉的 token 也算在輸出上限裡。不設 `reasoning_effort="low"` 並給足 `max_completion_tokens`，輸出會是空的。
- Groq 會拿工具的 schema 檢查模型填的參數，不合就整個退回。**選填欄位的型別一律寫成允許 null**（例如 `["string", "null"]`）。
- 模型不擅長日期換算。Tin 的 prompt 附有日期對照表，`calendar_propose` 還會核對日期和星期是否一致。

---

## 4. 專案結構

```
├─ README.md                 # 安裝與啟動
├─ CLAUDE.md                 # 這份文件
├─ start.sh                  # 一鍵啟動（資料庫＋後端＋前端）
├─ docker-compose.yml        # PostgreSQL（pgvector/pgvector:pg16），只綁 127.0.0.1
├─ .env.example              # 設定範本，不含真實金鑰
├─ db/schema.sql             # 資料庫結構（首次啟動自動執行）
├─ docs/
│  ├─ api.md                 # 前後端合約
│  └─ frontend-v7.md         # 前端的角色、地點、互動流程
├─ frontend/index.html       # 整座島（單一檔案）
├─ uploads/                  # 上傳的原始檔（不進 git）
└─ backend/
   ├─ requirements.txt
   ├─ config/agents.yaml     # 三位主角的個性、prompt、工具、模型
   ├─ app/
   │  ├─ main.py             # FastAPI app、CORS、路由、/ws
   │  ├─ config.py           # 從 .env 讀設定
   │  ├─ db.py               # 連線池、fetch_all / fetch_one / execute
   │  ├─ events.py           # emit(type, data)：唯一的 WebSocket 廣播
   │  ├─ errors.py           # 統一錯誤格式＋送出 error 事件
   │  ├─ routers/            # subjects, documents, brain, agents, quizzes, calendar,
   │  │                      # council, logs, eval, health
   │  ├─ services/
   │  │  ├─ ingest.py        # 上傳處理管線
   │  │  ├─ parsing.py       # PDF / DOCX / MD 依標題切段
   │  │  ├─ embedding.py     # Gemini
   │  │  ├─ extraction.py    # 抽概念與關係、合併
   │  │  ├─ retrieval.py     # 混合檢索（向量＋關鍵字＋圖譜，RRF）
   │  │  ├─ graph.py         # NetworkX
   │  │  ├─ quiz.py          # 出題、交卷、錯題本
   │  │  ├─ calendar.py      # Google 授權、月曆、信箱
   │  │  ├─ council.py       # 長老會議
   │  │  ├─ evaluation.py    # RAG 評估
   │  │  ├─ llm.py           # 呼叫 Groq（見第 3 節）
   │  │  └─ retry.py         # 重試：指數退避、遵守 retry-after
   │  ├─ agents/
   │  │  ├─ loop.py          # agent 迴圈、暫停與接續
   │  │  ├─ tools.py         # 工具的定義與執行
   │  │  └─ runs.py          # agent_runs / run_steps、角色的鎖
   │  └─ prompts/            # 所有 prompt 都是獨立的 .md 檔
   ├─ scripts/               # init_db、import_eval、list_chunks
   └─ tests/                 # pytest，103 個
```

---

## 5. 執行環境與資安

- 啟動：`./start.sh`（細節見 README）
- 所有設定從 `.env` 讀：`DATABASE_URL`、`GROQ_API_KEY`、`GEMINI_API_KEY`、`GOOGLE_CLIENT_SECRET_FILE`、`FRONTEND_ORIGIN`、`UPLOAD_DIR`
- 後端 `127.0.0.1:8000`、前端 `127.0.0.1:5500`、資料庫 `127.0.0.1:5432`，**全部只綁本機**
- CORS 只允許 `FRONTEND_ORIGIN`
- 金鑰只存在 `.env`；`client_secret.json` 與 `.env` 都被 `.gitignore` 排除；Google token 存在 `oauth_tokens` 資料表
- 不做登入

---

## 6. 後端：各功能的做法

### 6.1 事件與工作日誌
- 所有模組都呼叫 `events.emit(type, data)`，事件種類見 `docs/api.md`
- `run_steps` 就是工作日誌：用 `runs.add_step()` 寫入，會同時送出 `log.append`
- 狀態改變用 `runs.set_status()` 送出 `agent.status`
- **同一角色同時只能做一件事**：每個角色一把鎖（`runs.lock_for`）。已上鎖時 API 回 409 `AGENT_BUSY`，而且**不送 `error` 事件**

### 6.2 上傳管線（`ingest.py`）
階段：`uploaded` → `parsing` → `chunking` → `embedding` → `extracting` → `done`，每一步更新 `documents.stage` 並送出 `document.progress`。任何一步失敗 → `failed`。

- 同一份檔案（SHA-256 相同）回 409；處理失敗的檔案要先刪除才能重傳
- 解析：PDF 依字體大小與粗體判斷標題並記頁碼；DOCX 依 Heading 樣式；MD 依 `#`
- 切段：依標題切，`heading` 存標題路徑；超過約 800 token 時在同一標題下再切
- 處理期間佔用 Scarecrow 的鎖，`agent.status` 的 tool 是 `build_brain`

### 6.3 抽概念與合併（`extraction.py`）
- 自己寫 prompt（`extract_concepts.md`），不使用 LightRAG、GraphRAG 套件
- JSON 解析失敗重試一次，再失敗就跳過該段並記錄
- 同一科目內 `normalized_name` 相同 → 同一個概念
- 名稱相似度達 0.8 → 把被較少段落提到的那個掛到另一個底下（設 `parent_id`），不刪除
- 刪除文件後，沒有段落提到、也沒有下層的概念會一併清掉

### 6.4 混合檢索（`retrieval.py`）
向量、關鍵字、圖譜三種方式各自至少取 10 個，權重平分，用 RRF（k=60）合併。回傳段落時附出處：`chunk_id`、`concept_id`、文件名、頁碼。

### 6.5 Agent 迴圈（`agents/loop.py`）
- 自己寫迴圈，不用 AISuite 自動執行工具的模式
- 最多 6 步，超過回「我做不到」，`agent_runs.status=step_limit`
- 對話歷史取最近 10 則
- **出處**：模型在句尾用 `[[段落 id]]` 標記，後端在串流途中把標記拿掉，只把被引用的段落當出處；忘了標就用檢索最相關的前 3 段
- **暫停與接續**：`calendar_propose` 建立信件後，整個迴圈的狀態存進 `run_steps.payload`，run 變成 `waiting` 並釋放鎖。這個 run 的信都決定後才接著做；全部被拒絕則直接結束，不重新提議

**各角色的工具**（設定在 `config/agents.yaml`）

| agent | 工具 |
|---|---|
| scarecrow | `search_brain`、`get_concept` |
| lion | `search_brain`、`make_quiz`、`get_wrong_book` |
| tin | `search_brain`、`calendar_list`、`calendar_propose`、`call_lion` |
| wizard | 不走 agent 迴圈，走固定的會議流程 |

`make_quiz` 只擬範圍，不直接出題。`call_lion` 會建立子 run（`parent_run_id`），並在 Lion 的捲軸開一個新話題。

### 6.6 出題（`quiz.py`）
- 只有選擇題（A–D），題數 1–20，一次呼叫出 5 題、分批進行
- 狀態：`scoping` → 使用者確認範圍 → `generating` → `ready` → 交卷 → `graded`
- 擬好的範圍存在 `quiz_scope`；`ready` 階段回傳的考卷不含答案和解析
- 交卷直接比對答案，**不呼叫 AI**；分數＝答對題數 ÷ 總題數 × 100，四捨五入
- 題目模板在 `prompts/quiz_template.md`（暫用版，作者之後會提供正式模板）。出題 prompt 另外要求多寫一行「段落：id」來對應出處
- 錯題本是資料庫 view `wrong_book`；重做用原題（`kind=retry`）；答對後保留並標示 `corrected`
- 沒有熟練度功能

### 6.7 行事曆與信箱（`calendar.py`）
- Google OAuth 用「網頁應用程式」類型，重新導向 URI 是 `http://127.0.0.1:8000/api/auth/google/callback`
- 讀取月曆直接呼叫 Google API，0 token
- 新增、修改、刪除**一律先變成信**（`approvals`），使用者按允許才寫入 Google
- 信只能是同一天內、有開始和結束時間的行程
- 信上的理由存在 `proposed` 的 JSON 裡，API 回傳時才拿出來
- 允許但寫入失敗：信的狀態是 `failed`，API 仍回 200，並送出 `error` 事件

### 6.8 長老會議（`council.py`）
5 位顧問各自回答 → 1 次匿名互評 → 主席整合成 `verdict`，合計 **7 次** Groq 呼叫。
- 「整理問題」是套 `council_frame.md` 模板，不呼叫 AI
- 發言順序：第一原理 → 執行者 → 反對者 → 擴張者 → 局外人 → 互評 → 主席
- 顧問與互評逐字串流；主席輸出 JSON，所以一次送出整段
- `agent.status` 的 tool 是 `council`

### 6.9 錯誤處理
- Groq、Gemini、Google 失敗先重試（最多 3 次，長老會議 6 次）；4xx（429 除外）不重試
- 最後仍失敗：回統一格式 `{"error": {"code", "message"}}`，並送出 `error` 事件（前端播放島民喊 help! 的動畫）
- 背景工作失敗：run 標成 `failed`，寫一筆 `kind=error` 的日誌
- 錯誤轉換統一用 `errors.describe()`

### 6.10 RAG 評估（`evaluation.py`）
`POST /api/eval/run` 對每道評估題跑檢索，算 hit rate@k 與 MRR。評估題用 `scripts/import_eval.py` 從 CSV 匯入，段落 id 用 `scripts/list_chunks.py` 查。**重新上傳講義後段落 id 會換新，評估題要重做。**

---

## 7. 前端（`frontend/index.html`）

單一 HTML 檔。主程式包在一個函式裡，外部碰不到裡面的變數，所以串接的程式必須寫在檔案內。

**後端串接區塊**在主程式結尾前，以 `/* ===== 後端串接（第 10 步）===== */` 開頭。做法：
- 原本的示範資料（`SUBJ`、`FILES`、`QB`、`LOG`…）清空，由後端載入後填回同名變數
- 原本的假函式（`chatSend`、`openQuiz` 相關、`openMail`…）在區塊裡重新指定內容，名稱與呼叫處不動
- v7 內部用「陣列第幾個」當編號，後端用資料庫 id，對照表（`SUBJ_ID`、`CID`、`ROOT`、`SRC_BY`…）都在這個區塊

**注意事項**
- 前端一定要透過 `http://127.0.0.1:5500` 開啟，直接雙擊檔案會被瀏覽器擋下
- 網址加 `?api=http://127.0.0.1:8001` 可以改連另一個後端（除錯用）
- 角色動畫是事件驅動的佇列：收到 `agent.status` 就排入對應的動作依序播放，回答文字不等動畫
- 圖譜只顯示最外層的主題，最多 40 個；其餘從概念面板的「相鄰概念」點進去

---

## 8. 測試

```
cd backend
.venv/bin/python -m pytest -q
```

- 每個 service 都有測試；Groq、Gemini、Google 一律用假物件（`tests/conftest.py` 的 `FakeAI`）
- 測試使用獨立的資料庫 `oz_island_test`，**每次執行都會重建**，不會碰到開發資料
- 需要 Docker 的資料庫在執行中

---

## 9. 不做的事

- 部署到網站、登入、帳號系統
- 熟練度與依熟練度上色
- Toto 的提醒或待辦（只會 Woof）
- 本週行事曆提醒
- 小島民的 AI 對話（他們的對話是前端寫死的選項式劇情）
- 股票分析、Notion 連結、Genie、把 AI 換成 Claude Code、雲端部署、AI 生成角色頭像（之後的個人版才考慮）
- 非選擇題、AI 批改

---

## 10. 寫程式的規範

- SQL 一律用參數化查詢，不要用字串拼接
- prompt 一律放在 `prompts/`，不寫死在程式裡
- 程式註解、工作日誌文字用中文；變數、函式、API 用英文
- 新增套件前先說明原因
- 改了行為就補測試

---

## 11. 目前狀態與待辦

原定的十個開發步驟都已完成並驗證過。還沒做或還沒驗證的：

- **正式的題目模板**：作者之後提供，換掉 `prompts/quiz_template.md`
- **RAG 評估題**：作者準備約 25 題後匯入
- **抽概念偏細**：會抽出「薪資」「努力」這類一般名詞，關係類型有時很長。要調整就改 `extract_concepts.md`，改完需重新上傳講義
- **Google 授權自動更新**：程式已寫，但還沒實際等到權杖過期來驗證
- **書架最多 6 座**：第 7 個以後的科目沒有書架可點（前端的已知限制）
