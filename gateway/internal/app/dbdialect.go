package app

// SQLite 数据库辅助层（v4.0.0 已收窄移除未使用的外置 MySQL/Postgres 方言分支，
// 保留 dbx/txx/rebind/insertID/upsert/schemaStatements 签名供全包零改动复用）。

import (
	"database/sql"
	"fmt"
	"strings"
)

type dbDialect int

const (
	dialectSQLite dbDialect = iota
)

var curDialect = dialectSQLite

type dbx struct{ raw *sql.DB }

func (d *dbx) Exec(q string, a ...any) (sql.Result, error) { return d.raw.Exec(rebind(q), a...) }
func (d *dbx) Query(q string, a ...any) (*sql.Rows, error) { return d.raw.Query(rebind(q), a...) }
func (d *dbx) QueryRow(q string, a ...any) *sql.Row        { return d.raw.QueryRow(rebind(q), a...) }
func (d *dbx) Begin() (*txx, error) {
	t, err := d.raw.Begin()
	if err != nil {
		return nil, err
	}
	return &txx{t}, nil
}

type txx struct{ raw *sql.Tx }

func (t *txx) Exec(q string, a ...any) (sql.Result, error) { return t.raw.Exec(rebind(q), a...) }
func (t *txx) Query(q string, a ...any) (*sql.Rows, error) { return t.raw.Query(rebind(q), a...) }
func (t *txx) QueryRow(q string, a ...any) *sql.Row        { return t.raw.QueryRow(rebind(q), a...) }
func (t *txx) Commit() error                               { return t.raw.Commit() }
func (t *txx) Rollback() error                             { return t.raw.Rollback() }

func rebind(q string) string {
	return q
}

// insertID 执行 INSERT 并返回 SQLite 自增主键。
func insertID(query string, args ...any) (int64, error) {
	res, err := getDB().Exec(query, args...)
	if err != nil {
		return 0, err
	}
	return res.LastInsertId()
}

// upsert 生成 SQLite 的「插入或按主键覆盖」语句。
func upsert(table string, cols, _ []string) string {
	ph := "?" + strings.Repeat(",?", len(cols)-1)
	collist := strings.Join(cols, ", ")
	return fmt.Sprintf("INSERT OR REPLACE INTO %s(%s) VALUES(%s)", table, collist, ph)
}

// schemaStatements 将 SQLite schema 拆分为独立语句逐条执行（先剥离 -- 行注释避免注释内分号误切）。
func schemaStatements(_ ...dbDialect) []string {
	var clean strings.Builder
	for _, ln := range strings.Split(schema, "\n") {
		if i := strings.Index(ln, "--"); i >= 0 {
			ln = ln[:i]
		}
		clean.WriteString(ln)
		clean.WriteByte('\n')
	}
	var out []string
	for _, part := range strings.Split(clean.String(), ";") {
		if stmt := strings.TrimSpace(part); stmt != "" {
			out = append(out, stmt)
		}
	}
	return out
}
