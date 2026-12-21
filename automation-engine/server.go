package main

import (
	"log"
	"log/slog"
	"os"

	"github.com/labstack/echo/v4"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

var AUTOMATION_ENGINE_PORT = os.Getenv("AUTOMATION_ENGINE_PORT")
var AUTOMATION_ENGINE_SECRET = os.Getenv("AUTOMATION_ENGINE_SECRET")

// newEngineAuth builds the API's bearer-token check from AUTOMATION_ENGINE_SECRET.
func newEngineAuth(secret string) (*server.BearerAuth, error) {
	auth, err := server.NewBearerAuth("AUTOMATION_ENGINE_SECRET", secret)
	if err != nil {
		return nil, err
	}
	auth.OnFailure = func(e server.AuthEvent) {
		slog.Warn("request blocked due to invalid authorization", "remote_host", e.RemoteHost, "token_sha256_prefix", e.Fingerprint, "now_blocked", e.Blocked)
	}
	return auth, nil
}

// mustEngineAuth stops the engine if AUTOMATION_ENGINE_SECRET is missing or too short.
func mustEngineAuth() *server.BearerAuth {
	auth, err := newEngineAuth(AUTOMATION_ENGINE_SECRET)
	if err != nil {
		log.Fatalf("refusing to start: %v", err)
	}
	return auth
}

func serve(auth *server.BearerAuth) {
	srv := echo.New()
	registerRoutes(srv, auth)
	if err := srv.Start(":" + AUTOMATION_ENGINE_PORT); err != nil {
		slog.Error("server error", "error", err)
	}
}

func registerRoutes(srv *echo.Echo, auth *server.BearerAuth) {
	api := srv.Group("/api")

	api.Use(auth.Middleware)

	find := func(c echo.Context) (*Automation, error) {
		a := registry.get(c.Param("id"))
		if a == nil {
			return nil, c.JSON(404, map[string]string{"error": "automation not found"})
		}
		return a, nil
	}
	ok := func(c echo.Context, a *Automation) error {
		return c.JSON(200, a.data())
	}

	// create an automation; the body is AutomationData (validated by the console)
	api.POST("/automations", func(c echo.Context) error {
		var d AutomationData
		if err := c.Bind(&d); err != nil || d.ID == "" {
			return c.JSON(400, map[string]string{"error": "invalid request body"})
		}
		if registry.get(d.ID) != nil {
			return c.JSON(409, map[string]string{"error": "an automation with this id exists"})
		}
		enable := d.Enabled
		d.Enabled = false
		a := newAutomation(d)
		registry.add(a)
		if enable {
			if err := a.Enable(); err != nil {
				a.save()
				return c.JSON(400, map[string]string{"error": "created, but could not enable it: " + err.Error()})
			}
		}
		a.save()
		slog.Info("automation created", "automation_id", d.ID)
		return c.JSON(201, a.data())
	})

	// replace an automation's definition, keeping its history and enabled state
	api.PUT("/automations/:id", func(c echo.Context) error {
		a, err := find(c)
		if a == nil {
			return err
		}
		var d AutomationData
		if err := c.Bind(&d); err != nil {
			return c.JSON(400, map[string]string{"error": "invalid request body"})
		}
		updateErr := a.Update(d)
		a.save()
		if updateErr != nil {
			return c.JSON(400, map[string]string{"error": "saved, but could not re-enable it: " + updateErr.Error()})
		}
		return ok(c, a)
	})

	deleteHandler := func(c echo.Context, id string) error {
		a := registry.get(id)
		if a == nil {
			return c.JSON(404, map[string]string{"error": "automation not found"})
		}
		a.Disable()
		registry.remove(id)
		deleteAutomationRow(id)
		slog.Info("automation deleted", "automation_id", id)
		return c.JSON(200, map[string]string{"status": "ok"})
	}
	api.DELETE("/automations/:id", func(c echo.Context) error { return deleteHandler(c, c.Param("id")) })
	api.POST("/automations/delete", func(c echo.Context) error {
		var request struct {
			ID string `json:"id"`
		}
		if err := c.Bind(&request); err != nil {
			return c.JSON(400, map[string]string{"error": "invalid request body"})
		}
		return deleteHandler(c, request.ID)
	})

	api.POST("/automations/:id/enable", func(c echo.Context) error {
		a, err := find(c)
		if a == nil {
			return err
		}
		if err := a.Enable(); err != nil {
			return c.JSON(400, map[string]string{"error": "could not enable automation: " + err.Error()})
		}
		a.save()
		return ok(c, a)
	})

	api.POST("/automations/:id/disable", func(c echo.Context) error {
		a, err := find(c)
		if a == nil {
			return err
		}
		a.Disable()
		a.save()
		return ok(c, a)
	})

	api.POST("/automations/:id/clear-logs", func(c echo.Context) error {
		a, err := find(c)
		if a == nil {
			return err
		}
		a.ClearRuns()
		a.save()
		return ok(c, a)
	})

	// run now: skips the trigger, conditions and cooldown. A dry run checks the
	// conditions and describes each action without doing it, and answers with the run.
	api.POST("/automations/:id/run", func(c echo.Context) error {
		a, err := find(c)
		if a == nil {
			return err
		}
		var request struct {
			DryRun bool           `json:"dry_run"`
			Event  map[string]any `json:"event"`
		}
		if err := c.Bind(&request); err != nil {
			return c.JSON(400, map[string]string{"error": "invalid request body"})
		}
		d := a.data()
		event := manualEvent(d.Trigger, request.Event)
		if request.DryRun {
			return c.JSON(200, a.execute("Checked by hand", event, true, true))
		}
		go a.execute("Run by hand", event, true, false)
		return c.JSON(202, map[string]string{"status": "started"})
	})

	// the console calls this when the automation's webhook URL receives a request
	api.POST("/automations/:id/webhook", func(c echo.Context) error {
		a, err := find(c)
		if a == nil {
			return err
		}
		var request struct {
			Payload any `json:"payload"`
		}
		if err := c.Bind(&request); err != nil {
			return c.JSON(400, map[string]string{"error": "invalid request body"})
		}
		d := a.data()
		if d.Trigger.Type != TriggerWebhook {
			return c.JSON(400, map[string]string{"error": "this automation is not triggered by a webhook"})
		}
		if !d.Enabled {
			return c.JSON(409, map[string]string{"error": "this automation is disabled"})
		}
		a.trigger("Webhook called", map[string]any{"kind": TriggerWebhook, "payload": request.Payload})
		return c.JSON(202, map[string]string{"status": "triggered"})
	})
}
