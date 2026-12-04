package main

import (
	"errors"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/x/ansi"
)

func TestDashboardFitsTerminalAndShowsSelectedEntry(t *testing.T) {
	at := time.Now()
	rows := []entry{
		{
			Key: "task:first", Status: "running", Group: "任务", Title: "核对卸载速率指标", Updated: at,
			Activity: &taskActivity{
				Message: &publicUpdate{At: at.Add(-time.Second), Text: "已读取测量样本，准备核对指标"},
				Tool:    &toolUpdate{At: at.Add(-2 * time.Second), Type: "commandExecution", Phase: "started"},
			},
		},
		{
			Key: "task:second", Status: "succeeded", Group: "任务",
			Title: "整理已经完成的长标题实验报告并收集所有指标与测量样本", Project: "Sionna",
			Updated: at, Finished: at,
			Jobs: []entry{{
				Key: "job:01234567-89ab-cdef-0123-456789abcdef", ParentKey: "task:second",
				Status: "failed", Group: "作业",
				Title: "01234567", Project: "Sionna", Updated: at, Finished: at,
			}},
		},
		{Key: "task:third", Status: "succeeded", Group: "任务", Title: "下一条任务"},
	}
	m := &dashboard{
		host: "58", rows: rows,
		snapshot: overview{At: at, TaskCount: 1, Truncated: true},
	}
	for _, size := range []tea.WindowSizeMsg{
		{Width: 128, Height: 28}, {Width: 86, Height: 24}, {Width: 44, Height: 18},
		{Width: 30, Height: 11}, {Width: 22, Height: 5}, {Width: 3, Height: 1},
	} {
		m.Update(size)
		lines := strings.Split(m.View(), "\n")
		if len(lines) > size.Height {
			t.Fatalf("height overflow at %+v: %d lines", size, len(lines))
		}
		for _, line := range lines {
			if w := ansi.StringWidth(line); w > size.Width-1 {
				t.Fatalf("width overflow at %+v: %d columns in %q", size, w, ansi.Strip(line))
			}
		}
	}
	m.Update(tea.WindowSizeMsg{Width: 128, Height: 28})
	plain := ansi.Strip(m.View())
	for _, expected := range []string{
		"已连接", "活动任务", "后台作业", "最近活动", "选中任务", "q 退出",
		"最近工具", "开始 · 执行命令", clock(at.Add(-2 * time.Second)),
		"公开进展", "已读取测量样本，准备核对指标", clock(at.Add(-time.Second)),
	} {
		if !strings.Contains(plain, expected) {
			t.Errorf("missing %q in rendered dashboard:\n%s", expected, plain)
		}
	}
	if strings.Contains(plain, "01234567") || strings.Contains(plain, "失败") {
		t.Fatalf("job appeared in the task list:\n%s", plain)
	}

	m.Update(tea.KeyMsg{Type: tea.KeyDown})
	m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	plain = ansi.Strip(m.View())
	parent := strings.Index(plain, "整理已经完成的长标题实验报告")
	child := strings.Index(plain, "↳")
	next := strings.Index(plain, "下一条任务")
	if parent < 0 || child <= parent || next <= child || !strings.Contains(plain, "选中任务") {
		t.Fatalf("expansion did not insert the job under the focused task:\n%s", plain)
	}
	short := ansi.Strip(m.renderList(m.visible(), m.selected, 40, 3))
	if !strings.Contains(short, "↳") || !strings.Contains(short, "01234567") {
		t.Fatalf("first job is off screen after expanding its task:\n%s", short)
	}

	m.Update(tea.KeyMsg{Type: tea.KeyDown})
	plain = ansi.Strip(m.View())
	for _, expected := range []string{
		"选中作业", "失败", "整理已经完成的长标题实验报告", "Sionna",
		"01234567-89ab-cdef-0123-456789abcdef", "下一条任务",
	} {
		if !strings.Contains(plain, expected) {
			t.Errorf("missing %q in rendered jobs:\n%s", expected, plain)
		}
	}
	m.Update(tea.KeyMsg{Type: tea.KeyLeft})
	if m.selectedEntry(m.visible()).Key != "task:second" || !m.expanded["task:second"] {
		t.Fatalf("did not return to the expanded parent: %+v", m)
	}
	m.Update(tea.KeyMsg{Type: tea.KeyEnter})
	if strings.Contains(ansi.Strip(m.View()), "01234567") {
		t.Fatal("enter did not hide the job below the selected task")
	}

	m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	plain = ansi.Strip(m.View())
	if !strings.Contains(plain, "进行中 · 1") || strings.Contains(plain, "失败") {
		t.Fatalf("filter did not leave only the active task:\n%s", plain)
	}
}

func TestExpandedJobsKeepSelectionThroughPoll(t *testing.T) {
	m := &dashboard{activeOnly: true}
	s := overview{
		Tasks:      []task{{ID: "parent", Status: "succeeded"}},
		ActiveJobs: []job{{ID: "job", Parent: "parent", Status: "running"}},
	}
	m.Update(pollResult{snapshot: s})
	m.Update(tea.KeyMsg{Type: tea.KeyRight})
	rows := m.visible()
	if len(rows) != 2 || rows[0].Key != "task:parent" || rows[1].Key != "job:job" {
		t.Fatalf("missing active job under its finished task: %+v", m.visible())
	}
	m.Update(tea.KeyMsg{Type: tea.KeyDown})
	s.ActiveJobs = []job{
		{ID: "job", Parent: "parent", Status: "running"},
		{ID: "new", Parent: "parent", Status: "running", Updated: time.Now()},
	}
	m.Update(pollResult{snapshot: s})
	if m.visible()[m.selected].Key != "job:job" {
		t.Fatalf("poll changed the selected job: %+v", m.visible()[m.selected])
	}
	s.ActiveJobs = s.ActiveJobs[1:]
	m.Update(pollResult{snapshot: s})
	if m.selectedEntry(m.visible()).Key != "task:parent" || !m.expanded["task:parent"] {
		t.Fatalf("poll did not return focus to the parent after its selected job disappeared")
	}
}

func TestDashboardShowsLastSnapshotWhenConnectionFails(t *testing.T) {
	m := &dashboard{
		host: "58", width: 80, height: 16,
		snapshot:  overview{At: time.Now()},
		rows:      []entry{{Title: "核对指标", Status: "succeeded", Group: "任务"}},
		pollError: errors.New("连接已关闭\x1b"),
	}
	plain := ansi.Strip(m.View())
	for _, expected := range []string{"重连中 · 上次快照", "连接已关闭", "核对指标"} {
		if !strings.Contains(plain, expected) {
			t.Fatalf("missing %q in reconnect view:\n%s", expected, plain)
		}
	}
}
