package main

import (
	"crypto/subtle"
	"log/slog"
	"os"
	"sync/atomic"

	"github.com/labstack/echo/v4"
)

var AUTOMATION_ENGINE_PORT = os.Getenv("AUTOMATION_ENGINE_PORT")
var AUTOMATION_ENGINE_SECRET = os.Getenv("AUTOMATION_ENGINE_SECRET")

func serve() {
	srv := echo.New()
	registerRoutes(srv)
	if err := srv.Start(":" + AUTOMATION_ENGINE_PORT); err != nil {
		slog.Error("server error", "error", err)
	}
}

func registerRoutes(srv *echo.Echo) {
	api := srv.Group("/api")

	var locked atomic.Bool
	api.Use(func(next echo.HandlerFunc) echo.HandlerFunc {
		return func(c echo.Context) error {
			if locked.Load() {
				slog.Info("request blocked due to lock", "path", c.Path(), "remote_addr", c.Request().RemoteAddr)
				return c.JSON(401, map[string]string{"error": "unauthorized"})
			}
			authorization := c.Request().Header.Get("Authorization")
			if subtle.ConstantTimeCompare([]byte(authorization), []byte("Bearer "+AUTOMATION_ENGINE_SECRET)) != 1 {
				slog.Info("request blocked due to invalid authorization", "path", c.Path(), "remote_addr", c.Request().RemoteAddr)
				locked.Store(true) // permanently lock the server if an invalid authorization is received
				return c.JSON(401, map[string]string{"error": "unauthorized"})
			}
			return next(c)
		}
	})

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
