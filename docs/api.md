# Oz Island API 規格

> 前後端串接的合約。前端（v7）與後端都以這份文件為準。
> 要改這份文件，必須先經過專案作者同意。

- 後端位址：`http://127.0.0.1:8000`
- REST 前綴：`/api`
- WebSocket：`ws://127.0.0.1:8000/ws`
- 格式：JSON（上傳檔案除外）；時間一律 ISO 8601
- FastAPI 會自動產生互動式文件：`http://127.0.0.1:8000/docs`

## 共通規則

**錯誤回應**

```json
{ "error": { "code": "RATE_LIMITED", "message": "Groq 額度暫時用完，稍後再試" } }
```

| HTTP | code | 何時 |
|---|---|---|
| 400 | `BAD_REQUEST` | 欄位缺少或格式錯誤 |
| 404 | `NOT_FOUND` | 找不到資料 |
| 409 | `CONFLICT` | 狀態不允許，例如對已交卷的考卷再交卷、重複上傳同一份檔案 |
| 409 | `AGENT_BUSY` | 該角色正在工作 |
| 429 | `RATE_LIMITED` | Groq 或 Gemini 額度用完 |
| 500 | `INTERNAL_ERROR` | 後端本身出錯，或資料庫連不上 |
| 502 | `UPSTREAM_ERROR` | Groq、Gemini、Google 呼叫失敗 |

發生錯誤時，後端**同時**透過 WebSocket 送出 `error` 事件，前端播放島民聚集到 Dorothy 家門口喊 help! 的動畫。
例外：`AGENT_BUSY` 不送 `error` 事件，前端只在對話框提示角色正在忙。

**非同步工作**：會呼叫 AI 的 API 一律立刻回傳 `202`＋工作 id，結果透過 WebSocket 送回。

**agent_id**：`scarecrow`、`tin`、`lion`、`wizard`

---

## 1. 科目

### `GET /api/subjects`
```json
[{ "id": 1, "name": "組織行為", "color": "#5E9FE6", "document_count": 3 }]
```

### `POST /api/subjects`
```json
// request
{ "name": "英文" }
// response 201：顏色由後端從固定色盤依序分配
{ "id": 2, "name": "英文", "color": "#F2B81E" }
```

---

## 2. 文件（上傳入口：Lion 讀書洞的圖書館、Dorothy 的家）

### `POST /api/documents`（multipart/form-data）
| 欄位 | 必填 | 說明 |
|---|---|---|
| `file` | ✔ | PDF、DOCX、MD |
| `subject_id` | 二選一 | 既有科目 |
| `subject_name` | 二選一 | 新科目名稱，後端自動建立 |

```json
// response 202
{ "id": 7, "subject_id": 1, "filename": "OB_Ch09.pdf", "stage": "uploaded" }
```
之後的進度用 WebSocket `document.progress` 送出。同一份檔案（hash 相同）回傳 409。

### `GET /api/documents?subject_id=1`
```json
[{ "id": 7, "subject_id": 1, "filename": "OB_Ch09.pdf", "stage": "done",
   "uploaded_at": "2026-11-16T10:00:00+08:00", "concept_count": 18 }]
```

### `GET /api/documents/{id}`
```json
{ "id": 7, "subject_id": 1, "filename": "OB_Ch09.pdf", "stage": "done", "error": null,
  "concepts": [{ "id": 3, "name": "雙因子理論" }] }
```

### `DELETE /api/documents/{id}` → 204（連同段落、向量、只出現在這份文件的概念）

---

## 3. 大腦

### `GET /api/brain/graph?subject_id=1`（subject_id 可省略＝全部科目）
```json
{
  "nodes": [{ "id": 3, "name": "雙因子理論", "subject_id": 1, "color": "#5E9FE6", "parent_id": 1 }],
  "edges": [{ "source": 3, "target": 5, "type": "屬於" }]
}
```
上下層關係（parent_id）也要畫成連線，type 固定為 `"上層主題"`。

### `GET /api/brain/concepts/{id}`
```json
{
  "id": 3, "name": "雙因子理論", "description": "...", "subject_id": 1,
  "parent": { "id": 1, "name": "激勵理論" },
  "neighbors": [{ "id": 5, "name": "保健因子", "type": "包含" }],
  "mentions": [{ "chunk_id": 42, "document": "OB_Ch09.pdf", "page": 12,
                 "heading": "第9章 > 9.2 激勵理論", "excerpt": "..." }]
}
```

### `GET /api/chunks/{id}`（「出處」按鈕、掃把飛到節點時使用）
```json
{ "id": 42, "document_id": 7, "document": "OB_Ch09.pdf", "page": 12,
  "heading": "第9章 > 9.2 激勵理論", "text": "...", "concept_ids": [3, 5] }
```

---

## 4. 四位主角對話

小烏鴉（Crow）與水晶球（Crystal Ball）也使用這組 API，分別對應 `scarecrow` 與 `wizard`。

### `POST /api/agents/{agent_id}/messages`
```json
// request（conversation_id 省略＝使用該角色最近一個對話串；new_conversation=true＝開新話題）
{ "text": "雙因子理論是什麼？", "conversation_id": 12, "new_conversation": false }
// response 202
{ "run_id": 88, "conversation_id": 12 }
```
- 回答透過 `message.delta` / `message.done` 送出；過程透過 `agent.status`、`log.append` 送出
- `wizard` 會啟動長老會議流程（等同 `POST /api/council`），回傳 `{ "run_id": null, "session_id": 5 }`
- 角色正在工作時回傳 409 `AGENT_BUSY`

### `GET /api/agents/{agent_id}/conversations`
```json
[{ "id": 12, "title": "雙因子理論", "created_at": "...", "message_count": 6 }]
```

### `GET /api/conversations/{id}/messages`（Dorothy 家的捲軸）
```json
[{ "id": 301, "role": "user", "content": "雙因子理論是什麼？", "sources": null, "created_at": "..." },
 { "id": 302, "role": "assistant", "content": "...", "sources": [{ "chunk_id": 42, "concept_id": 3, "document": "OB_Ch09.pdf", "page": 12 }], "created_at": "..." }]
```

---

## 5. 出題（Lion 讀書洞）

流程：選科目＋指令＋題數 → Lion 提出範圍 → 確認範圍與題數 → 出題 → 點黑板放大作答 → 整份交卷 → 批改。

### `POST /api/quizzes`
```json
// request
{ "subject_id": 1, "instruction": "考第 9 章激勵理論，偏應用題", "num_questions": 5 }
// response 202
{ "id": 20, "status": "scoping" }
```
範圍準備好時送出 `quiz.update`（status 仍為 scoping，附上 proposed_scope）。

### `GET /api/quizzes/{id}`
```json
// scoping 階段
{ "id": 20, "subject_id": 1, "status": "scoping", "num_questions": 5,
  "proposed_scope": [{ "concept_id": 3, "name": "雙因子理論", "checked": true }] }

// ready 階段：不含答案、不含解析
{ "id": 20, "status": "ready", "kind": "normal",
  "questions": [{ "id": 101, "position": 1, "stem": "...",
                  "options": { "A": "...", "B": "...", "C": "...", "D": "..." } }] }

// graded 階段：見 submit 的回應
```

### `PUT /api/quizzes/{id}/scope`
```json
// request
{ "concept_ids": [3, 5, 8], "num_questions": 5 }
// response 202
{ "id": 20, "status": "generating" }
```

### `POST /api/quizzes/{id}/submit`（整份交卷）
```json
// request（沒作答的題目算錯）
{ "answers": { "101": "B", "102": "A" } }
// response 200
{ "id": 20, "status": "graded", "score": 80,
  "results": [{ "question_id": 101, "chosen": "B", "answer": "B", "is_correct": true,
                "explanation": "...", "source": { "chunk_id": 42, "document": "OB_Ch09.pdf", "page": 12 } }] }
```
分數＝答對題數 ÷ 總題數 × 100，四捨五入為整數。批改是直接比對答案，不呼叫 AI。

### `GET /api/quizzes?subject_id=1`
```json
[{ "id": 20, "kind": "normal", "status": "graded", "score": 80, "num_questions": 5, "created_at": "..." }]
```

### `GET /api/wrong-book?subject_id=1`
```json
[{ "question_id": 101, "subject_id": 1, "status": "wrong", "stem": "...", "options": {...},
   "last_chosen": "C", "answer": "B", "explanation": "...", "source": {...}, "first_wrong_at": "..." }]
```
status：`wrong`（還沒答對過）或 `corrected`（重做時答對過，保留在錯題本）。

### `POST /api/wrong-book/retry`
```json
// request（question_ids 省略＝該科目所有 status 為 wrong 的題目）
{ "subject_id": 1, "question_ids": [101, 105] }
// response 201：直接是 ready 狀態的考卷，用原題，不改寫
{ "id": 21, "kind": "retry", "status": "ready" }
```

---

## 6. 行事曆與信箱

### Google 授權
- `GET /api/auth/google/status` → `{ "connected": true }`
- `GET /api/auth/google/login` → 302 轉到 Google 授權頁
- `GET /api/auth/google/callback` → 存 token 後轉回前端

### `GET /api/calendar/events?month=2026-11`（Tin Woodman's Cottage 牆上的月曆，0 token）
```json
[{ "id": "google_event_id", "title": "實習", "start": "2026-11-09T08:00:00+08:00",
   "end": "2026-11-09T12:00:00+08:00", "description": null }]
```

### `GET /api/approvals?status=pending`（Mailbox）
```json
[{ "id": 4, "action": "create", "status": "pending", "created_at": "...",
   "proposed": { "title": "讀組織行為", "start": "2026-11-17T19:00:00+08:00",
                 "end": "2026-11-17T21:00:00+08:00", "description": "第 9 章" },
   "final": null, "google_event_id": null, "reason": "下週二晚上沒有行程" }]
```

### `PATCH /api/approvals/{id}`（手動修改信件內容）
```json
// request：只送要改的欄位
{ "start": "2026-11-17T20:00:00+08:00", "end": "2026-11-17T22:00:00+08:00" }
// response 200：回傳更新後的 approval，修改內容存在 final
```

### `POST /api/approvals/{id}/approve` → 200
用 final（沒改過就用 proposed）寫入 Google 行事曆。成功 status＝approved；失敗 status＝failed 並送出 `error` 事件。

### `POST /api/approvals/{id}/reject` → 200
status＝rejected，流程結束，不重新提議。

---

## 7. 長老會議（Wizard of Oz、Crystal Ball）

### `POST /api/council`
```json
// request
{ "question": "期末專題要不要加股票功能？" }
// response 202
{ "session_id": 5 }
```

### `GET /api/council/{id}`
```json
{ "id": 5, "question": "...", "status": "done",
  "turns": [{ "round": "answer", "advisor": "contrarian", "content": "..." }],
  "verdict": { "agree": "...", "clash": "...", "blind_spots": "...",
               "recommendation": "...", "first_step": "..." } }
```

### `GET /api/council` → 歷史會議清單

**advisor 與巫師形態的對應**（前端依此切換形態）

| advisor | 觀點 | 巫師形態 |
|---|---|---|
| `first_principles` | 第一原理 | 巨大的頭 |
| `executor` | 執行者 | 美麗的女士 |
| `contrarian` | 反對者 | 可怕的野獸 |
| `expansionist` | 擴張者 | 火球 |
| `outsider` | 局外人 | 看不見的聲音 |
| `chair` | 主席 | 小老頭 |
| `reviewers` | 合併互評 | 前端自行決定 |

---

## 8. 工作日誌（Dorothy 的家）

### `GET /api/logs?agent=tin&limit=100`（agent 省略＝全部）
```json
[{ "id": 900, "t": "2026-11-16T11:02:00+08:00", "who": "Tin Woodman",
   "agent_id": "tin", "kind": "tool_call", "tool": "search_brain",
   "text": "查大腦：組織行為 範圍", "run_id": 88 }]
```

---

## 9. RAG 評估

- `POST /api/eval/run` `{ "top_k": 5 }` → 202 `{ "id": 3 }`
- `GET /api/eval/runs` → `[{ "id": 3, "top_k": 5, "hit_rate": 0.84, "mrr": 0.71, "created_at": "..." }]`

## 10. 其他
- `GET /api/health` → `{ "db": "ok", "groq": "configured", "gemini": "configured", "google": "connected" }`

---

# WebSocket 事件（`/ws`）

連線後由後端單向推送。每則事件：

```json
{ "type": "agent.status", "ts": "2026-11-16T11:02:00+08:00", "data": { ... } }
```

| type | data | 前端用途 |
|---|---|---|
| `agent.status` | `{ agent, state, tool, run_id }` | 見下方狀態表 |
| `message.delta` | `{ run_id, conversation_id, agent, text }` | 回答逐字出現（text 為新增的片段） |
| `message.done` | `{ run_id, conversation_id, message_id, sources }` | 顯示「出處」按鈕 |
| `log.append` | `{ id, t, who, agent_id, kind, tool, text, run_id }` | 工作日誌新增一行 |
| `document.progress` | `{ document_id, subject_id, stage, error }` | 紙張沿黃磚路移動 |
| `quiz.update` | `{ quiz_id, status, proposed_scope? }` | 黑板狀態 |
| `approval.created` | `{ approval }` | 信箱有新信 |
| `approval.updated` | `{ approval }` | 信件被修改、允許、拒絕 |
| `council.turn` | `{ session_id, round, advisor, text, done }` | 巫師切換形態、水晶球逐字顯示 |
| `council.done` | `{ session_id, verdict }` | 主席結論 |
| `error` | `{ scope, code, message, agent? }` | 島民聚集到 Dorothy 家門口喊 help! |

**agent.status 的 state**

| state | 意思 | 前端表現 |
|---|---|---|
| `idle` | 閒置 | 不顯示狀態 |
| `thinking` | 等待模型回應 | 頭上轉圈圈 |
| `tool` | 正在使用工具（附 tool 名稱） | 走到工具對應的地點，做符合角色的工作 |
| `waiting` | 等使用者確認信件 | 停在原地，呼叫 Dorothy |
| `done` | 完成 | 頭上「!」 |

**各角色的工具名稱**（地點對應由前端決定）

| agent | tool |
|---|---|
| scarecrow | `search_brain`, `get_concept`, `build_brain`（整理上傳的講義；由上傳管線送出，不是模型呼叫的工具） |
| tin | `search_brain`, `calendar_list`, `calendar_propose`, `call_lion` |
| lion | `search_brain`, `make_quiz`, `get_wrong_book` |
| wizard | 固定流程，state 只會是 thinking / tool / done |
