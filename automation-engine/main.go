package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	_ "time/tzdata" // schedules and time windows take IANA time zones even where the OS has none
)

var DATABASE_URL = os.Getenv("DATABASE_URL")
var pool *pgxpool.Pool

func main() {
	// server.Call (machine daemons) uses the default client; never wait forever on one
	http.DefaultClient.Timeout = 10 * time.Second

	auth := mustEngineAuth()

	if err := load(); err != nil {
		slog.Error("failed to load automations from database", "error", err)
		return
	}
	defer pool.Close()
	slog.Info("loaded automations from database", "count", len(registry.list()))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	watch(ctx)
	go usage.run(ctx)
	go (&networkCollector{}).run(ctx)
	serve(auth)
}

func load() error {
	pgxconfig, err := pgxpool.ParseConfig(DATABASE_URL)
	if err != nil {
		return fmt.Errorf("parse database URL: %w", err)
	}
	pool, err = pgxpool.NewWithConfig(context.Background(), pgxconfig)
	if err != nil {
		return fmt.Errorf("connect to database: %w", err)
	}

	rows, err := pool.Query(context.Background(), "SELECT automation_id, json_data FROM console_automation")
	if err != nil {
		return fmt.Errorf("query automations from database: %w", err)
	}
	type row struct {
		id   string
		data []byte
	}
	var loaded []row
	for rows.Next() {
		var r row
		if err := rows.Scan(&r.id, &r.data); err != nil {
			slog.Error("failed to scan automation from database", "error", err)
			continue
		}
		loaded = append(loaded, r)
	}
	rows.Close()

	for _, r := range loaded {
		var d AutomationData
		if err := json.Unmarshal(r.data, &d); err != nil || d.Version != SchemaVersion {
			// older automations are converted by the console's migrations; run them first
			slog.Error("skipping automation in an unknown format (run the console migrations)", "automation_id", r.id, "error", err)
			continue
		}
		a := newAutomation(d)
		registry.add(a)
		if d.Enabled {
			a.d.Enabled = false
			if err := a.Enable(); err != nil {
				slog.Error("could not enable automation; it is now disabled", "automation_id", d.ID, "error", err)
				a.mu.Lock()
				a.d.LastSkip = "Disabled when the engine started: " + err.Error()
				a.mu.Unlock()
				a.save()
			}
		}
	}
	return nil
}

var saveAutomation = func(d AutomationData) {
	_, err := pool.Exec(context.Background(),
		"INSERT INTO console_automation (automation_id, json_data) VALUES ($1, $2) ON CONFLICT (automation_id) DO UPDATE SET json_data = EXCLUDED.json_data",
		d.ID, d)
	if err != nil {
		slog.Error("failed to save automation", "automation_id", d.ID, "error", err)
	}
}

var deleteAutomationRow = func(id string) {
	if _, err := pool.Exec(context.Background(), "DELETE FROM console_automation WHERE automation_id = $1", id); err != nil {
		slog.Error("failed to delete automation", "automation_id", id, "error", err)
	}
}
