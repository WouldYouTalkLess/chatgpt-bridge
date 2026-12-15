package main

import (
	"bufio"
	"context"
	"encoding/json"
	"os"
	"reflect"
	"testing"
	"time"
)

func TestSSHArguments(t *testing.T) {
	args, err := sshArgs("58", "gpt-bridge-console-mcp-0.2.0")
	if err != nil || args[len(args)-2] != "58" ||
		args[len(args)-1] != `exec "$HOME/.local/bin/gpt-bridge-console-mcp-0.2.0"` {
		t.Fatalf("bad args: %v %v", args, err)
	}
	args, err = sshArgs("58", "")
	if err != nil || args[len(args)-1] != `exec "$HOME/.local/bin/codex-chatgpt-bridge" monitor-stdio` {
		t.Fatalf("default SSH command did not use Bridge itself: %v %v", args, err)
	}

	for _, pair := range [][2]string{
		{"-oProxyCommand", "gpt-bridge-console-mcp"},
		{"58", "gpt-bridge-console-mcp;sh"},
		{"58", "../gpt-bridge-console-mcp"},
	} {
		if _, err := sshArgs(pair[0], pair[1]); err == nil {
			t.Fatalf("accepted invalid SSH arguments %q", pair)
		}
	}
}

func TestCompletionTransitions(t *testing.T) {
	now := time.Now()
	tracker := completions{}
	running := entry{Key: "task:1", Status: "running"}
	finished := entry{Key: "task:2", Status: "succeeded", Updated: now.Add(-time.Hour)}
	if alerts := tracker.update(now, []entry{running, finished}); len(alerts) != 0 {
		t.Fatal("initial snapshot replayed existing tasks")
	}
	running.Status = "succeeded"
	job := entry{Key: "job:1", Status: "failed", Finished: now.Add(time.Second)}
	stale := entry{Key: "task:3", Status: "succeeded", Updated: now.Add(-time.Minute)}
	if alerts := tracker.update(now.Add(2*time.Second), []entry{running, finished, job, stale}); !reflect.DeepEqual(alerts, []entry{running, job}) {
		t.Fatalf("unexpected completion events: %+v", alerts)
	}
	if alerts := tracker.update(now.Add(3*time.Second), []entry{job, running}); len(alerts) != 0 {
		t.Fatalf("replayed completion events: %+v", alerts)
	}
}

func TestConsoleProtocolWithBothSnapshotFormats(t *testing.T) {
	for _, format := range []string{"grouped", "legacy"} {
		t.Run(format, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
			defer cancel()
			c := &client{ctx: ctx, argv: []string{os.Args[0], "-test.run=^TestConsoleRecorder$", "--", format}}
			defer c.close()
			first, err := c.snapshot()
			if err != nil {
				t.Fatal(err)
			}
			rows := first.entries()
			if len(rows) != 2 || rows[0].Key != "task:task-a" || rows[0].Title != "核对 SAE 指标" {
				t.Fatalf("unexpected rows: %+v", rows)
			}
			if len(rows[0].Jobs) != 1 || rows[0].Jobs[0].Key != "job:job-a" {
				t.Fatalf("missing job relation: %+v", rows[0])
			}
			activity := rows[0].Activity
			if format == "grouped" {
				if activity == nil || activity.Message == nil || activity.Message.Text != "准备核对" ||
					activity.Tool == nil || activity.Tool.Phase != "started" {
					t.Fatalf("missing task activity: %+v", activity)
				}
			} else if activity != nil {
				t.Fatalf("legacy snapshot unexpectedly returned task activity: %+v", activity)
			}
			second, err := c.snapshot()
			if err != nil || !second.At.After(first.At) || second.entries()[0].Jobs[0].Status != "succeeded" {
				t.Fatalf("second poll did not reuse the connection: %+v %v", second, err)
			}
			if format == "grouped" && second.entries()[0].Activity.Tool.Phase != "completed" {
				t.Fatalf("second poll did not refresh the tool activity: %+v", second.entries()[0].Activity)
			}
		})
	}
}

func TestConsoleRecorder(t *testing.T) {
	if len(os.Args) < 2 || (os.Args[len(os.Args)-1] != "grouped" && os.Args[len(os.Args)-1] != "legacy") {
		return
	}
	format := os.Args[len(os.Args)-1]
	in := bufio.NewScanner(os.Stdin)
	out := json.NewEncoder(os.Stdout)
	polls := 0
	for in.Scan() {
		var req struct {
			ID     int                   `json:"id"`
			Method string                `json:"method"`
			Params struct{ Name string } `json:"params"`
		}
		if json.Unmarshal(in.Bytes(), &req) != nil {
			os.Exit(2)
		}
		var result any
		switch req.Method {
		case "initialize":
			name := "gpt-bridge-console"
			if format == "grouped" {
				name = "codex-chatgpt-bridge"
			}
			result = map[string]any{"serverInfo": map[string]string{"name": name}}
		case "notifications/initialized":
			continue
		case "tools/call":
			if req.Params.Name != "bridge_monitor_overview" {
				os.Exit(2)
			}
			polls++
			at := time.Date(2026, 1, 1, 0, 0, polls, 0, time.UTC)
			t1 := task{ID: "task-a", Title: "核对 SAE 指标", Project: "sionna", Status: "running", Updated: at}
			t2 := task{ID: "old-task", Status: "succeeded", Updated: at.Add(-time.Hour)}
			j := job{ID: "job-a", Parent: t1.ID, Status: "queued", Updated: at.Add(-time.Second)}
			if polls > 1 {
				j.Status = "succeeded"
			}
			s := overview{At: at, TaskCount: 1}
			if format == "grouped" {
				phase := "started"
				if polls > 1 {
					phase = "completed"
				}
				t1.Activity = &taskActivity{
					Message: &publicUpdate{At: at.Add(-time.Second), Text: "准备核对"},
					Tool:    &toolUpdate{At: at, Type: "commandExecution", Phase: phase},
				}
				t1.Jobs = []job{j}
				s.Tasks = []task{t1, t2}
			} else {
				s.ActiveTasks, s.RecentTasks, s.ActiveJobs = []task{t1}, []task{t2}, []job{j}
			}
			result = map[string]any{"structuredContent": s}
		default:
			os.Exit(2)
		}
		if out.Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": result}) != nil {
			os.Exit(2)
		}
	}
	os.Exit(0)
}

func TestTerminalTextFiltersControls(t *testing.T) {
	if got := clean("名\x1b\a\u202e称\n第二行"); got != "名称 第二行" {
		t.Fatalf("clean returned %q", got)
	}
}

func TestDirectJobsAreStandalone(t *testing.T) {
	s := overview{
		ActiveJobs: []job{{ID: "direct", Title: "检查指标", Status: "running"}},
		RecentJobs: []job{{ID: "done", Status: "succeeded"}},
	}
	rows := s.entries()
	if len(rows) != 2 || rows[0].Key != "job:direct" || rows[0].ParentKey != "" ||
		rows[0].Title != "检查指标" || rows[1].Key != "job:done" {
		t.Fatalf("unexpected standalone jobs: %+v", rows)
	}
}
