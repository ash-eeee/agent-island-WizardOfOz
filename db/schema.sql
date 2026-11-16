-- Oz Island 後端資料庫結構
-- PostgreSQL 16 + pgvector + pg_trgm
-- 建議映像檔：pgvector/pgvector:pg16

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- =========================================================
-- A. 大腦
-- =========================================================

CREATE TABLE subjects (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    color       TEXT NOT NULL,                 -- 例如 '#5E9FE6'，翡翠城節點依科目上色
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE documents (
    id            SERIAL PRIMARY KEY,
    subject_id    INT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    filename      TEXT NOT NULL,
    file_type     TEXT NOT NULL CHECK (file_type IN ('pdf', 'docx', 'md')),
    file_hash     TEXT NOT NULL UNIQUE,        -- SHA-256，避免重複上傳
    storage_path  TEXT NOT NULL,
    stage         TEXT NOT NULL DEFAULT 'uploaded'
                  CHECK (stage IN ('uploaded', 'parsing', 'chunking', 'embedding',
                                   'extracting', 'done', 'failed')),
    error         TEXT,
    uploaded_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_documents_subject ON documents(subject_id);

CREATE TABLE chunks (
    id           SERIAL PRIMARY KEY,
    document_id  INT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index  INT NOT NULL,
    heading      TEXT,                          -- 依標題切段時的標題路徑，例如 '第3章 > 3.2 激勵理論'
    text         TEXT NOT NULL,
    page         INT,                           -- PDF 頁碼；docx / md 為 NULL
    token_count  INT,
    embedding    vector(768),                   -- gemini-embedding-001，output_dimensionality=768
    UNIQUE (document_id, chunk_index)
);
CREATE INDEX idx_chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX idx_chunks_text_trgm ON chunks USING gin (text gin_trgm_ops);

CREATE TABLE concepts (
    id               SERIAL PRIMARY KEY,
    subject_id       INT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,
    normalized_name  TEXT NOT NULL,             -- 小寫、去空白與標點，用來合併重複概念
    description      TEXT,
    parent_id        INT REFERENCES concepts(id) ON DELETE SET NULL,  -- 上層主題
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (subject_id, normalized_name)
);
CREATE INDEX idx_concepts_parent ON concepts(parent_id);

CREATE TABLE concept_mentions (
    concept_id  INT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    chunk_id    INT NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    PRIMARY KEY (concept_id, chunk_id)
);
CREATE INDEX idx_mentions_chunk ON concept_mentions(chunk_id);

CREATE TABLE relations (
    id                 SERIAL PRIMARY KEY,
    source_id          INT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    target_id          INT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    relation_type      TEXT NOT NULL,
    description        TEXT,
    evidence_chunk_id  INT REFERENCES chunks(id) ON DELETE SET NULL,
    UNIQUE (source_id, target_id, relation_type)
);

-- =========================================================
-- B. 出題
-- =========================================================

CREATE TABLE quizzes (
    id             SERIAL PRIMARY KEY,
    subject_id     INT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL DEFAULT 'normal' CHECK (kind IN ('normal', 'retry')),
    instruction    TEXT,
    num_questions  INT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'scoping'
                   CHECK (status IN ('scoping', 'generating', 'ready', 'graded', 'failed')),
    score          INT,                         -- 0–100
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    submitted_at   TIMESTAMPTZ
);

CREATE TABLE quiz_scope (
    quiz_id     INT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    concept_id  INT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    PRIMARY KEY (quiz_id, concept_id)
);

CREATE TABLE questions (
    id               SERIAL PRIMARY KEY,
    origin_quiz_id   INT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    stem             TEXT NOT NULL,
    options          JSONB NOT NULL,            -- {"A": "...", "B": "...", "C": "...", "D": "..."}
    answer           CHAR(1) NOT NULL CHECK (answer IN ('A', 'B', 'C', 'D')),
    explanation      TEXT,
    source_chunk_id  INT REFERENCES chunks(id) ON DELETE SET NULL
);

-- 考卷由哪些題目組成；錯題重做會重用原題
CREATE TABLE quiz_items (
    quiz_id      INT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    question_id  INT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    position     INT NOT NULL,
    PRIMARY KEY (quiz_id, question_id)
);

CREATE TABLE question_concepts (
    question_id  INT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    concept_id   INT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    PRIMARY KEY (question_id, concept_id)
);

CREATE TABLE attempts (
    id           SERIAL PRIMARY KEY,
    quiz_id      INT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    question_id  INT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    chosen       CHAR(1) CHECK (chosen IN ('A', 'B', 'C', 'D')),  -- NULL＝沒作答，算錯
    is_correct   BOOLEAN NOT NULL,
    answered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (quiz_id, question_id)
);
CREATE INDEX idx_attempts_question ON attempts(question_id);

-- 錯題本：曾經答錯的題目；之後只要答對過一次，標示 corrected
CREATE VIEW wrong_book AS
WITH first_wrong AS (
    SELECT question_id, MIN(answered_at) AS first_wrong_at
    FROM attempts
    WHERE NOT is_correct
    GROUP BY question_id
)
SELECT
    fw.question_id,
    qz.subject_id,
    fw.first_wrong_at,
    CASE
        WHEN EXISTS (
            SELECT 1 FROM attempts a
            WHERE a.question_id = fw.question_id
              AND a.is_correct
              AND a.answered_at > fw.first_wrong_at
        ) THEN 'corrected'
        ELSE 'wrong'
    END AS status
FROM first_wrong fw
JOIN questions q  ON q.id  = fw.question_id
JOIN quizzes  qz ON qz.id = q.origin_quiz_id;

-- =========================================================
-- C. Agent 與對話
-- =========================================================

CREATE TABLE conversations (
    id          SERIAL PRIMARY KEY,
    agent_id    TEXT NOT NULL CHECK (agent_id IN ('scarecrow', 'tin', 'lion', 'wizard')),
    title       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE messages (
    id               SERIAL PRIMARY KEY,
    conversation_id  INT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role             TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content          TEXT NOT NULL,
    sources          JSONB,                     -- [{"chunk_id":1,"concept_id":3,"document":"...","page":12}]
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_messages_conv ON messages(conversation_id, created_at);

CREATE TABLE agent_runs (
    id               SERIAL PRIMARY KEY,
    agent_id         TEXT NOT NULL,
    conversation_id  INT REFERENCES conversations(id) ON DELETE SET NULL,
    parent_run_id    INT REFERENCES agent_runs(id) ON DELETE SET NULL,  -- 例：Tin 呼叫 Lion
    status           TEXT NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running', 'waiting', 'done', 'failed', 'step_limit')),
    tokens_in        INT DEFAULT 0,
    tokens_out       INT DEFAULT 0,
    error            TEXT,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at         TIMESTAMPTZ
);

-- 每一步＝工作日誌
CREATE TABLE run_steps (
    id          SERIAL PRIMARY KEY,
    run_id      INT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    step_no     INT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('thought', 'tool_call', 'tool_result', 'final', 'error')),
    tool_name   TEXT,
    summary     TEXT NOT NULL,                  -- 給工作日誌顯示的一行中文
    payload     JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_run_steps_time ON run_steps(created_at);

-- =========================================================
-- D. 行事曆與信箱
-- =========================================================

CREATE TABLE approvals (
    id               SERIAL PRIMARY KEY,
    run_id           INT REFERENCES agent_runs(id) ON DELETE SET NULL,
    action           TEXT NOT NULL CHECK (action IN ('create', 'update', 'delete')),
    google_event_id  TEXT,                      -- update / delete 時必填
    proposed         JSONB NOT NULL,            -- Tin Woodman 的提議
    final            JSONB,                     -- 使用者修改後實際送出的版本
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'approved', 'rejected', 'failed')),
    error            TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at       TIMESTAMPTZ
);
CREATE INDEX idx_approvals_status ON approvals(status);

CREATE TABLE oauth_tokens (
    provider    TEXT PRIMARY KEY,               -- 'google'
    token       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =========================================================
-- E. 長老會議
-- =========================================================

CREATE TABLE council_sessions (
    id               SERIAL PRIMARY KEY,
    question         TEXT NOT NULL,
    framed_question  TEXT,
    verdict          JSONB,                     -- {agree, clash, blind_spots, recommendation, first_step}
    status           TEXT NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running', 'done', 'failed')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE council_turns (
    id          SERIAL PRIMARY KEY,
    session_id  INT NOT NULL REFERENCES council_sessions(id) ON DELETE CASCADE,
    round       TEXT NOT NULL CHECK (round IN ('answer', 'review', 'chair')),
    advisor     TEXT NOT NULL,                  -- contrarian / first_principles / expansionist / outsider / executor / reviewers / chair
    content     TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =========================================================
-- F. RAG 評估
-- =========================================================

CREATE TABLE eval_questions (
    id                  SERIAL PRIMARY KEY,
    subject_id          INT REFERENCES subjects(id) ON DELETE CASCADE,
    question            TEXT NOT NULL,
    expected_chunk_ids  INT[] NOT NULL
);

CREATE TABLE eval_runs (
    id          SERIAL PRIMARY KEY,
    top_k       INT NOT NULL,
    hit_rate    REAL,
    mrr         REAL,
    details     JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
