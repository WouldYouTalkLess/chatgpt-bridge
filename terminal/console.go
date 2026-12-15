package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os/exec"
	"regexp"
	"sort"
	"sync"
	"time"
)

const maxFrame = 256 * 1024

var (
	hostPattern     = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$`)
	launcherPattern = regexp.MustCompile(`^gpt-bridge-console-mcp(?:[-.][A-Za-z0-9]+)*$`)
)

func sshArgs(host, launcher string) ([]string, error) {
	if !hostPattern.MatchString(host) {
		return nil, errors.New("请使用有效的 SSH 别名")
	}
	command := `exec "$HOME/.local/bin/codex-chatgpt-bridge" monitor-stdio`
	if launcher != "" {
		if !launcherPattern.MatchString(launcher) {
			return nil, errors.New("请使用已安装的 Console 命令名")
		}
		command = `exec "$HOME/.local/bin/` + launcher + `"`
	}
	return []string{
		"/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
		"-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no",
		"-o", "ClearAllForwardings=yes", "-o", "ControlPath=none",
		"-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
		host, command,
	}, nil
}

type task struct {
	ID       string        `json:"task_id"`
	Title    string        `json:"task_title"`
	Project  string        `json:"project_name"`
	Status   string        `json:"status"`
	Updated  time.Time     `json:"last_activity_at"`
	Finished time.Time     `json:"finished_at"`
	Jobs     []job         `json:"jobs"`
	Activity *taskActivity `json:"activity"`
}

type taskActivity struct {
	Message *publicUpdate `json:"message"`
	Tool    *toolUpdate   `json:"tool"`
}

type publicUpdate struct {
	At   time.Time `json:"at"`
	Text string    `json:"text"`
}

type toolUpdate struct {
	At    time.Time `json:"at"`
	Type  string    `json:"type"`
	Phase string    `json:"phase"`
}

type job struct {
	ID       string    `json:"job_id"`
	Parent   string    `json:"parent_task_id"`
	Title    string    `json:"task_title"`
	Project  string    `json:"project_name"`
	Status   string    `json:"status"`
	Updated  time.Time `json:"updated_at"`
	Finished time.Time `json:"finished_at"`
}

type overview struct {
	At          time.Time `json:"snapshot_at"`
	Tasks       []task    `json:"tasks"`
	ActiveTasks []task    `json:"active_tasks"`
	RecentTasks []task    `json:"recent_tasks"`
	Workflow    []task    `json:"workflow_tasks"`
	ActiveJobs  []job     `json:"active_jobs"`
	RecentJobs  []job     `json:"recent_jobs"`
	TaskCount   int       `json:"active_tasks_count"`
	JobCount    int       `json:"active_jobs_count"`
	Truncated   bool      `json:"truncated"`
}

type entry struct {
	Key, Title, Project, Status, Group string
	ParentKey                          string
	Updated, Finished                  time.Time
	Activity                           *taskActivity
	Jobs                               []entry
}

func (e entry) active() bool {
	if active(e.Status) {
		return true
	}
	for _, j := range e.Jobs {
		if active(j.Status) {
			return true
		}
	}
	return false
}

func (s overview) entries() []entry {
	tasks, jobs := map[string]task{}, map[string]job{}
	for _, group := range [][]task{s.RecentTasks, s.Workflow, s.ActiveTasks, s.Tasks} {
		for _, t := range group {
			if t.ID == "" {
				continue
			}
			tasks[t.ID] = t
			for _, j := range t.Jobs {
				j.Parent = t.ID
				jobs[j.ID] = j
			}
		}
	}
	for _, group := range [][]job{s.RecentJobs, s.ActiveJobs} {
		for _, j := range group {
			if j.Parent == "" {
				j.Parent = jobs[j.ID].Parent
			}
			jobs[j.ID] = j
		}
	}

	rows := make([]entry, 0, len(tasks))
	children := make(map[string][]entry)
	for _, j := range jobs {
		if j.ID == "" {
			continue
		}
		if j.Parent == "" {
			rows = append(rows, entry{
				Key: "job:" + j.ID, Title: titleOrID(j.Title, j.ID), Project: j.Project,
				Status: j.Status, Group: "作业", Updated: j.Updated, Finished: j.Finished,
			})
			continue
		}
		t, found := tasks[j.Parent]
		if !found || (t.Status == "" && j.Updated.After(t.Updated)) {
			t = task{ID: j.Parent, Title: j.Title, Project: j.Project, Updated: j.Updated}
			tasks[j.Parent] = t
		}
		children[j.Parent] = append(children[j.Parent], entry{
			Key: "job:" + j.ID, ParentKey: "task:" + j.Parent,
			Title: shortID(j.ID), Project: j.Project, Status: j.Status,
			Group: "作业", Updated: j.Updated, Finished: j.Finished,
		})
	}
	for _, t := range tasks {
		jobs := children[t.ID]
		for i := range jobs {
			if jobs[i].Project == "" {
				jobs[i].Project = t.Project
			}
		}
		sortEntries(jobs)
		rows = append(rows, entry{
			Key: "task:" + t.ID, Title: titleOrID(t.Title, t.ID), Project: t.Project,
			Status: t.Status, Group: "任务", Updated: t.Updated, Finished: t.Finished,
			Activity: t.Activity, Jobs: jobs,
		})
	}
	sortEntries(rows)
	return rows
}

func flatEntries(tasks []entry) []entry {
	rows := make([]entry, 0, len(tasks))
	for _, t := range tasks {
		rows = append(rows, t)
		for _, j := range t.Jobs {
			j.Title = t.Title + " · " + j.Title
			rows = append(rows, j)
		}
	}
	sortEntries(rows)
	return rows
}

func sortEntries(rows []entry) {
	sort.Slice(rows, func(i, j int) bool {
		a, b := rows[i], rows[j]
		if a.active() != b.active() {
			return a.active()
		}
		if !a.Updated.Equal(b.Updated) {
			return a.Updated.After(b.Updated)
		}
		return a.Key < b.Key
	})
}

func shortID(id string) string { return id[:min(8, len(id))] }

func titleOrID(title, id string) string {
	if title != "" {
		return title
	}
	return "Task " + shortID(id)
}

type client struct {
	ctx  context.Context
	argv []string
	mu   sync.Mutex
	rpc  *rpcSession
}

func (c *client) snapshot() (overview, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	var snapshot overview
	if c.rpc == nil {
		rpc, err := startRPC(c.ctx, c.argv)
		if err != nil {
			return snapshot, fmt.Errorf("无法启动 Console 连接: %w", err)
		}
		c.rpc = rpc
		var hello struct {
			ServerInfo struct{ Name string } `json:"serverInfo"`
		}
		err = rpc.call(8*time.Second, "initialize", map[string]any{
			"protocolVersion": "2025-11-25", "capabilities": map[string]any{},
			"clientInfo": map[string]string{"name": "gpt-bridge-terminal", "version": "0.2.4"},
		}, &hello)
		if err != nil || (hello.ServerInfo.Name != "codex-chatgpt-bridge" &&
			hello.ServerInfo.Name != "gpt-bridge-console") {
			c.disconnect()
			if err != nil {
				return snapshot, fmt.Errorf("Bridge 握手失败（检查 SSH 和远端 Bridge 版本）: %w", err)
			}
			return snapshot, errors.New("SSH 端点没有返回 GPT Bridge 身份")
		}
		if err := rpc.encoder.Encode(map[string]any{
			"jsonrpc": "2.0", "method": "notifications/initialized",
		}); err != nil {
			c.disconnect()
			return snapshot, errors.New("Console 连接已关闭")
		}
	}
	var reply struct {
		Snapshot overview `json:"structuredContent"`
		IsError  bool     `json:"isError"`
	}
	err := c.rpc.call(5*time.Second, "tools/call", map[string]any{
		"name": "bridge_monitor_overview", "arguments": map[string]any{},
	}, &reply)
	if err != nil {
		c.disconnect()
		return snapshot, err
	}
	if reply.IsError {
		return snapshot, errors.New("Console 暂时无法读取任务快照")
	}
	if reply.Snapshot.At.IsZero() {
		c.disconnect()
		return snapshot, errors.New("Console 返回的快照缺少时间")
	}
	return reply.Snapshot, nil
}

func (c *client) disconnect() {
	if c.rpc != nil {
		c.rpc.close()
		c.rpc = nil
	}
}

func (c *client) close() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.disconnect()
}

type rpcSession struct {
	ctx     context.Context
	cancel  context.CancelFunc
	cmd     *exec.Cmd
	input   io.WriteCloser
	output  io.ReadCloser
	encoder *json.Encoder
	frames  chan []byte
	seq     int
}

func startRPC(parent context.Context, argv []string) (*rpcSession, error) {
	ctx, cancel := context.WithCancel(parent)
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	input, err := cmd.StdinPipe()
	if err != nil {
		cancel()
		return nil, err
	}
	output, err := cmd.StdoutPipe()
	if err != nil {
		cancel()
		input.Close()
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		cancel()
		input.Close()
		output.Close()
		return nil, err
	}
	rpc := &rpcSession{ctx: ctx, cancel: cancel, cmd: cmd, input: input, output: output,
		encoder: json.NewEncoder(input), frames: make(chan []byte)}
	go func() {
		defer close(rpc.frames)
		scanner := bufio.NewScanner(output)
		scanner.Buffer(make([]byte, 4096), maxFrame)
		for scanner.Scan() {
			select {
			case rpc.frames <- append([]byte(nil), scanner.Bytes()...):
			case <-ctx.Done():
				return
			}
		}
	}()
	return rpc, nil
}

func (r *rpcSession) close() {
	r.cancel()
	r.input.Close()
	r.output.Close()
	// Drain the reader before Wait closes the process pipes.
	for range r.frames {
	}
	_ = r.cmd.Wait()
}

func (r *rpcSession) call(timeout time.Duration, method string, params map[string]any, dest any) error {
	r.seq++
	if err := r.encoder.Encode(map[string]any{
		"jsonrpc": "2.0", "id": r.seq, "method": method, "params": params,
	}); err != nil {
		return errors.New("无法写入 Console 连接")
	}
	ctx, cancel := context.WithTimeout(r.ctx, timeout)
	defer cancel()
	for {
		select {
		case <-ctx.Done():
			return errors.New("等待 Console 响应超时或已取消")
		case frame, ok := <-r.frames:
			if !ok {
				return errors.New("Console 连接已断开或响应超过大小限制")
			}
			var response struct {
				Version string          `json:"jsonrpc"`
				ID      *int            `json:"id"`
				Result  json.RawMessage `json:"result"`
				Error   json.RawMessage `json:"error"`
			}
			if json.Unmarshal(frame, &response) != nil || response.Version != "2.0" {
				return errors.New("Console 返回无效的 JSON-RPC 消息")
			}
			if response.ID == nil {
				continue
			}
			if *response.ID != r.seq || len(response.Error) != 0 ||
				len(response.Result) == 0 || json.Unmarshal(response.Result, dest) != nil {
				return errors.New("Console 返回了无法读取的响应")
			}
			return nil
		}
	}
}
