package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/resend/resend-go/v2"
)

var slackBotToken = os.Getenv("SLACK_BOT_TOKEN")

var httpClient = &http.Client{Timeout: 15 * time.Second}

const maxWait = time.Hour

// runAction does one action and returns what happened. With dryRun it only says what it
// would do. manual says the run was started by hand. cancel is closed when the
// automation is disabled or deleted (it stops waits).
func runAction(a *AutomationData, action Action, ctx Context, dryRun, manual bool, cancel <-chan struct{}) (string, error) {
	event, _ := ctx.Data["event"].(map[string]any)
	switch action.Type {
	case ActionEmail:
		subject := renderTemplate(action.Subject, ctx)
		if dryRun {
			return fmt.Sprintf("Would email %s: %q", action.To, subject), nil
		}
		return fmt.Sprintf("Emailed %s", action.To), sendEmail(action.To, subject, renderTemplate(action.Body, ctx))
	case ActionSlack:
		if dryRun {
			return fmt.Sprintf("Would post to Slack %s: %q", action.ConversationID, renderTemplate(action.Message, ctx)), nil
		}
		return fmt.Sprintf("Posted to Slack %s", action.ConversationID), sendSlack(action.ConversationID, renderTemplate(action.Message, ctx))
	case ActionWebhook:
		method := strings.ToUpper(action.Method)
		if method == "" {
			method = http.MethodPost
		}
		if dryRun {
			return fmt.Sprintf("Would send %s %s", method, action.URL), nil
		}
		status, err := sendWebhook(method, action.URL, webhookBody(action, ctx))
		return fmt.Sprintf("%s %s answered %s", method, action.URL, status), err
	case ActionWait:
		d := time.Duration(action.Seconds * float64(time.Second))
		if d > maxWait {
			d = maxWait
		}
		if dryRun {
			return fmt.Sprintf("Would wait %s", d), nil
		}
		select {
		case <-time.After(d):
			return fmt.Sprintf("Waited %s", d), nil
		case <-cancel:
			return "", fmt.Errorf("stopped: the automation was disabled or deleted while waiting")
		}
	case ActionAutomationToggle:
		target := registry.get(action.AutomationID)
		if target == nil {
			return "", fmt.Errorf("automation %s does not exist", action.AutomationID)
		}
		name := target.data().Name
		if dryRun {
			return fmt.Sprintf("Would %s automation %q", action.Operation, name), nil
		}
		var err error
		if action.Operation == "enable" {
			err = target.Enable()
		} else {
			err = target.Disable()
		}
		if err == nil {
			target.save()
		}
		return fmt.Sprintf("%sd automation %q", capitalize(action.Operation), name), err
	}
	// deployment.* and vm.power run in the console
	return runConsoleAction(a, action, event, dryRun, manual)
}

func capitalize(s string) string {
	if s == "" {
		return s
	}
	return strings.ToUpper(s[:1]) + s[1:]
}

func sendEmail(to, subject, body string) error {
	client, from, err := loadEmailSettings(context.Background(), pool)
	if err != nil {
		return fmt.Errorf("load email settings: %w", err)
	}
	if client == nil || from == "" {
		return fmt.Errorf("email is not configured in console settings")
	}
	_, err = client.Emails.Send(&resend.SendEmailRequest{
		From:    "Infrastructure Automation Engine <" + from + ">",
		To:      []string{to},
		Subject: subject,
		Text:    body,
	})
	if err != nil {
		return fmt.Errorf("send email: %w", err)
	}
	return nil
}

func sendSlack(channel, text string) error {
	if slackBotToken == "" {
		return fmt.Errorf("SLACK_BOT_TOKEN is not set for the automation engine")
	}
	payload, _ := json.Marshal(map[string]string{"channel": channel, "text": text})
	req, err := http.NewRequest(http.MethodPost, "https://slack.com/api/chat.postMessage", bytes.NewReader(payload))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+slackBotToken)
	req.Header.Set("Content-Type", "application/json; charset=utf-8")
	resp, err := httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("send Slack message: %w", err)
	}
	defer resp.Body.Close()
	// Slack answers 200 even when it refuses the message; the body says whether it worked
	var result struct {
		OK    bool   `json:"ok"`
		Error string `json:"error"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil || resp.StatusCode != http.StatusOK {
		return fmt.Errorf("slack answered %s", resp.Status)
	}
	if !result.OK {
		return fmt.Errorf("slack refused the message: %s", result.Error)
	}
	return nil
}

// webhookBody is the action's body template, or by default JSON describing the run.
func webhookBody(action Action, ctx Context) []byte {
	if strings.TrimSpace(action.Body) != "" {
		return []byte(renderTemplate(action.Body, ctx))
	}
	data, _ := json.Marshal(map[string]any{
		"automation": ctx.Data["automation"],
		"event":      ctx.Data["event"],
		"time":       ctx.Data["time"],
	})
	return data
}

func sendWebhook(method, url string, body []byte) (string, error) {
	req, err := http.NewRequest(method, url, bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "mechanicaldinosaurs-automation-engine")
	resp, err := httpClient.Do(req)
	if err != nil {
		return "no answer", fmt.Errorf("send webhook: %w", err)
	}
	defer resp.Body.Close()
	io.Copy(io.Discard, io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode >= 300 {
		return resp.Status, fmt.Errorf("webhook answered %s", resp.Status)
	}
	return resp.Status, nil
}
