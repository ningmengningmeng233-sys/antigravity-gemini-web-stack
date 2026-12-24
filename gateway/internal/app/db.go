package app

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"
)

var (
	db     *sql.DB
	dbw    *dbx
	dbOnce sync.Once
)

const schema = `
CREATE TABLE IF NOT EXISTS proxies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    url          TEXT NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 1,
    weight       INTEGER NOT NULL DEFAULT 1,
    fail_count   INTEGER NOT NULL DEFAULT 0,
    last_used    INTEGER,
    last_error   TEXT,
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              INTEGER NOT NULL,
    request_id      TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL,
    upstream_model  TEXT,
    proxy_id        INTEGER,
    proxy_name      TEXT,
    account_id      INTEGER,
    account_label   TEXT,
    status          INTEGER NOT NULL,
    error           TEXT,
    ttfb_ms         INTEGER,
    total_ms        INTEGER NOT NULL,
    prompt_chars    INTEGER NOT NULL,
    response_chars  INTEGER NOT NULL,
    prompt_tokens   INTEGER NOT NULL,
    output_tokens   INTEGER NOT NULL,
    endpoint        TEXT,
    stream          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS idx_requests_proxy ON requests(proxy_id);
CREATE INDEX IF NOT EXISTS idx_requests_model ON requests(model);
CREATE INDEX IF NOT EXISTS idx_requests_reqid ON requests(request_id);

-- Hourly aggregate (永久保留，明细只留 30 天)
CREATE TABLE IF NOT EXISTS stats_hourly (
    bucket          INTEGER NOT NULL,    -- unix ts of hour start
    model           TEXT NOT NULL,
    proxy_id        INTEGER NOT NULL,    -- 0 = no proxy
    requests        INTEGER NOT NULL DEFAULT 0,
    successes       INTEGER NOT NULL DEFAULT 0,
    failures        INTEGER NOT NULL DEFAULT 0,
    total_ms        INTEGER NOT NULL DEFAULT 0,
    p50_ms          INTEGER NOT NULL DEFAULT 0,
    p95_ms          INTEGER NOT NULL DEFAULT 0,
    prompt_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket, model, proxy_id)
);
CREATE INDEX IF NOT EXISTS idx_hourly_bucket ON stats_hourly(bucket);

-- Daily aggregate (永久保留)
CREATE TABLE IF NOT EXISTS stats_daily (
    bucket          INTEGER NOT NULL,
    model           TEXT NOT NULL,
    proxy_id        INTEGER NOT NULL,
    requests        INTEGER NOT NULL DEFAULT 0,
    successes       INTEGER NOT NULL DEFAULT 0,
    failures        INTEGER NOT NULL DEFAULT 0,
    total_ms        INTEGER NOT NULL DEFAULT 0,
    p50_ms          INTEGER NOT NULL DEFAULT 0,
    p95_ms          INTEGER NOT NULL DEFAULT 0,
    prompt_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket, model, proxy_id)
);
CREATE INDEX IF NOT EXISTS idx_daily_bucket ON stats_daily(bucket);

CREATE TABLE IF NOT EXISTS sessions (
    token        TEXT PRIMARY KEY,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

-- Cookie 池：每行一个 Google 登录态账号（一整串 gemini.google.com cookie）。
-- 请求时按 last_used_at 最久优先挑一个 enabled 的，天然轮转 + 分散单 IP 上限。
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT NOT NULL DEFAULT '',      -- 用户可命名（一般填邮箱）
    cookie        TEXT NOT NULL,                 -- 完整 cookie 串 "k=v; k=v"
    status        TEXT NOT NULL DEFAULT 'enabled', -- enabled | disabled
    note          TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    last_used_at  INTEGER NOT NULL DEFAULT 0,     -- 上次被挑中发请求的时刻
    last_ok_at    INTEGER NOT NULL DEFAULT 0,     -- 上次请求成功的时刻
    last_error    TEXT NOT NULL DEFAULT '',
    fail_count    INTEGER NOT NULL DEFAULT 0,     -- 连续失败次数（成功归零）
    proxy_id      INTEGER NOT NULL DEFAULT 0,     -- 绑定的出口，0 = 还没绑
    authuser      INTEGER NOT NULL DEFAULT 0      -- 浏览器多号登录时的账号序号（/u/N），0 = 默认号
);
CREATE INDEX IF NOT EXISTS idx_accounts_pick ON accounts(status, last_used_at);
`

func migrateSQLiteSchema(conn *sql.DB) {
	// 幂等列迁移：老 SQLite 库补齐新增列（已存在时忽略错误，零破坏老数据库）。
	_, _ = conn.Exec(`ALTER TABLE requests ADD COLUMN upstream_model TEXT`)
	_, _ = conn.Exec(`ALTER TABLE requests ADD COLUMN account_id INTEGER`)
	_, _ = conn.Exec(`ALTER TABLE requests ADD COLUMN account_label TEXT`)
	_, _ = conn.Exec(`ALTER TABLE requests ADD COLUMN request_id TEXT NOT NULL DEFAULT ''`)
	_, _ = conn.Exec(`CREATE INDEX IF NOT EXISTS idx_requests_reqid ON requests(request_id)`)
	_, _ = conn.Exec(`ALTER TABLE accounts ADD COLUMN proxy_id INTEGER NOT NULL DEFAULT 0`)
	_, _ = conn.Exec(`ALTER TABLE accounts ADD COLUMN authuser INTEGER NOT NULL DEFAULT 0`)
	_, _ = conn.Exec(`ALTER TABLE requests DROP COLUMN prompt_preview`)
	_, _ = conn.Exec(`ALTER TABLE requests DROP COLUMN response_preview`)
}

func getDB() *dbx {
	dbOnce.Do(func() {
		curDialect = dialectSQLite
		path := cfg.DBPath
		if path == "" {
			path = "./data/gemini.db"
		}
		sqliteDir := filepath.Dir(path)
		if err := os.MkdirAll(sqliteDir, 0o755); err != nil {
			fmt.Fprintf(os.Stderr, "[db] 建目录 %s 失败: %v\n%s", sqliteDir, err, dbPermHint(sqliteDir))
			os.Exit(1)
		}
		connStr := fmt.Sprintf("file:%s?_pragma=journal_mode(WAL)&_pragma=busy_timeout(5000)&_pragma=foreign_keys(1)", path)
		conn, err := sql.Open("sqlite", connStr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[db] open failed: %v\n", err)
			os.Exit(1)
		}
		conn.SetMaxOpenConns(8)
		conn.SetMaxIdleConns(4)
		conn.SetConnMaxLifetime(0)

		// 若老库已有 requests 表但还没有 request_id 列，先执行幂等列迁移再建索引，防止 idx_requests_reqid 失败。
		migrateSQLiteSchema(conn)

		for _, stmt := range schemaStatements(curDialect) {
			if _, err := conn.Exec(stmt); err != nil {
				if strings.HasPrefix(strings.ToUpper(strings.TrimSpace(stmt)), "CREATE INDEX") {
					continue
				}
				fmt.Fprintf(os.Stderr, "[db] 初始化失败: %v\n  语句: %s\n%s", err, stmt, dbPermHint(sqliteDir))
				os.Exit(1)
			}
		}
		migrateSQLiteSchema(conn)

		db = conn
		dbw = &dbx{conn}
		loadPersistedDowngrades()
		logf("[db] opened sqlite path=%s", path)
	})
	return dbw
}

// closeDB cleanly closes the SQLite connection during graceful shutdown so WAL flushes safely.
func closeDB() {
	if db != nil {
		_ = db.Close()
	}
}

// Request rows ───────────────────────────────────────────────────────────────

type RequestRow struct {
	ID            int64  `json:"id"`
	TS            int64  `json:"ts"`
	RequestID     string `json:"request_id"`
	Model         string `json:"model"`
	UpstreamModel string `json:"upstream_model"`
	ProxyID       *int64 `json:"proxy_id"`
	ProxyName     string `json:"proxy_name"`
	AccountID     *int64 `json:"account_id"`
	AccountLabel  string `json:"account_label"`
	Status        int    `json:"status"`
	Error         string `json:"error"`
	TTFBMs        *int64 `json:"ttfb_ms"`
	TotalMs       int64  `json:"total_ms"`
	PromptChars   int    `json:"prompt_chars"`
	ResponseChars int    `json:"response_chars"`
	PromptTokens  int    `json:"prompt_tokens"`
	OutputTokens  int    `json:"output_tokens"`
	Endpoint      string `json:"endpoint"`
	Stream        int    `json:"stream"`
}

// RequestRecord 是各协议入口记录请求元数据的统一入参（供 recordRequestWithID 使用；
// prompt/response 正文绝不落库，仅在内存计算字符数与 token 数）。
type RequestRecord struct {
	Endpoint string
	Model    string
	Prompt   string
	Response string
	Result   *StreamResult
	Status   int
	Error    string
	Stream   bool
}

func buildRequestRow(rec RequestRecord, requestID string) *RequestRow {
	resp := stripDataURLs(rec.Response)
	r := &RequestRow{
		TS:            time.Now().Unix(),
		RequestID:     strings.TrimSpace(requestID),
		Model:         rec.Model,
		Status:        rec.Status,
		Error:         rec.Error,
		PromptChars:   len(rec.Prompt),
		ResponseChars: len(resp),
		PromptTokens:  countTokens(rec.Prompt),
		OutputTokens:  countTokens(resp),
		Endpoint:      rec.Endpoint,
	}
	if rec.Stream {
		r.Stream = 1
	}
	if res := rec.Result; res != nil {
		r.UpstreamModel = res.UpstreamModel
		r.TotalMs = res.TotalMs
		r.TTFBMs = &res.TTFBMs
		if res.ProxyID > 0 {
			r.ProxyID = &res.ProxyID
		}
		r.ProxyName = res.ProxyName
		if res.AccountID > 0 {
			r.AccountID = &res.AccountID
		}
		r.AccountLabel = res.AccountLabel
	}
	return r
}

// recordRequestWithID 记录一条带 X-Request-ID 的请求元数据到 requests 表（异步写入）。
func recordRequestWithID(rec RequestRecord, requestID string) {
	r := buildRequestRow(rec, requestID)
	go insertRequest(r)
}

func insertRequest(r *RequestRow) {
	_, err := getDB().Exec(`INSERT INTO requests
        (ts, request_id, model, upstream_model, proxy_id, proxy_name, account_id, account_label,
         status, error, ttfb_ms, total_ms,
         prompt_chars, response_chars, prompt_tokens, output_tokens,
         endpoint, stream)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
		r.TS, r.RequestID, r.Model, r.UpstreamModel, r.ProxyID, r.ProxyName, r.AccountID, r.AccountLabel,
		r.Status, r.Error, r.TTFBMs, r.TotalMs,
		r.PromptChars, r.ResponseChars, r.PromptTokens, r.OutputTokens,
		r.Endpoint, r.Stream)
	if err != nil {
		logf("[db] insert request failed: %v", err)
	}
}

// Sessions ───────────────────────────────────────────────────────────────────

func createSession(token string, ttl time.Duration) {
	now := time.Now().Unix()
	_, err := getDB().Exec(upsert("sessions", []string{"token", "created_at", "expires_at"}, []string{"token"}),
		token, now, now+int64(ttl.Seconds()))
	if err != nil {
		logf("[db] session insert failed: %v", err)
	}
}

func validSession(token string) bool {
	if token == "" {
		return false
	}
	var exp int64
	err := getDB().QueryRow(`SELECT expires_at FROM sessions WHERE token=?`, token).Scan(&exp)
	if err != nil {
		return false
	}
	return time.Now().Unix() < exp
}

// KV helpers ─────────────────────────────────────────────────────────────────

func kvGet(k string) string {
	if dbw == nil {
		getDB()
	}
	var v string
	if err := dbw.QueryRow(`SELECT v FROM kv WHERE k=?`, k).Scan(&v); err != nil {
		return ""
	}
	return v
}

func kvSet(k, v string) error {
	if dbw == nil {
		getDB()
	}
	_, err := dbw.Exec(upsert("kv", []string{"k", "v"}, []string{"k"}), k, v)
	return err
}

func kvDelete(k string) error {
	if dbw == nil {
		getDB()
	}
	_, err := dbw.Exec(`DELETE FROM kv WHERE k=?`, k)
	return err
}

// dbPermHint 在数据库打不开时给出可操作的提示。
func dbPermHint(dir string) string {
	uid := os.Getuid()
	return fmt.Sprintf(""+
		"      当前进程 uid=%d，写不进目录 %s。\n"+
		"      Docker 部署最常见的原因是 bind mount 的宿主目录属主是 root，\n"+
		"      而镜像以 nonroot(65532) 运行。两种解法：\n"+
		"        1) 改用具名卷（推荐）：volumes 写 gw2a-data:/data\n"+
		"        2) 保留 bind mount 就把属主改过来：sudo chown -R 65532:65532 ./data\n",
		uid, dir)
}
