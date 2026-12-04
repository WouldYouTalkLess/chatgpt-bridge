package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"strings"
	"time"
	"unicode"

	tea "github.com/charmbracelet/bubbletea"
)

func clean(s string) string {
	return strings.Map(func(r rune) rune {
		switch {
		case unicode.IsSpace(r):
			return ' '
		case unicode.IsControl(r), unicode.Is(unicode.Cf, r):
			return -1
		default:
			return r
		}
	}, s)
}

type pollResult struct {
	snapshot overview
	err      error
}

type tick struct{}
type notificationResult struct{ err error }

type dashboard struct {
	client      *client
	host        string
	interval    time.Duration
	native      bool
	busy        bool
	activeOnly  bool
	width       int
	height      int
	selected    int
	expanded    map[string]bool
	snapshot    overview
	rows        []entry
	pollError   error
	notifyError error
	completed   completions
}

func (m *dashboard) poll() tea.Cmd {
	if m.busy {
		return nil
	}
	m.busy = true
	return func() tea.Msg {
		snapshot, err := m.client.snapshot()
		return pollResult{snapshot, err}
	}
}

func (m *dashboard) schedule() tea.Cmd {
	return tea.Tick(m.interval, func(time.Time) tea.Msg { return tick{} })
}

func (m *dashboard) Init() tea.Cmd { return tea.Batch(m.schedule(), m.poll()) }

func (m *dashboard) visibleTasks() []entry {
	if !m.activeOnly {
		return m.rows
	}
	end := 0
	for end < len(m.rows) && m.rows[end].active() {
		end++
	}
	return m.rows[:end]
}

func (m *dashboard) visible() []entry {
	tasks := m.visibleTasks()
	if len(m.expanded) == 0 {
		return tasks
	}
	rows := make([]entry, 0, len(tasks))
	for _, task := range tasks {
		rows = append(rows, task)
		if m.expanded[task.Key] {
			rows = append(rows, task.Jobs...)
		}
	}
	return rows
}

func (m *dashboard) selectedEntry(rows []entry) entry {
	if m.selected < len(rows) {
		return rows[m.selected]
	}
	return entry{}
}

func (m *dashboard) selectKey(rows []entry, key string) bool {
	for i, row := range rows {
		if row.Key == key {
			m.selected = i
			return true
		}
	}
	return false
}

func (m *dashboard) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width, m.height = msg.Width, msg.Height
	case tea.KeyMsg:
		rows := m.visible()
		current := m.selectedEntry(rows)
		switch msg.String() {
		case "q", "ctrl+c":
			return m, tea.Quit
		case "esc", "left":
			if current.ParentKey != "" {
				m.selectKey(rows, current.ParentKey)
			} else if m.expanded[current.Key] {
				delete(m.expanded, current.Key)
			} else if msg.String() == "esc" {
				return m, tea.Quit
			}
		case "r":
			return m, m.poll()
		case "a":
			m.activeOnly = !m.activeOnly
			m.selected = 0
		case "enter", "right":
			if len(current.Jobs) != 0 {
				if msg.String() == "enter" && m.expanded[current.Key] {
					delete(m.expanded, current.Key)
				} else {
					if m.expanded == nil {
						m.expanded = make(map[string]bool)
					}
					m.expanded[current.Key] = true
				}
			}
		case "up", "k":
			m.selected = max(0, m.selected-1)
		case "down", "j":
			m.selected = min(max(0, len(rows)-1), m.selected+1)
		}
	case tick:
		return m, tea.Batch(m.schedule(), m.poll())
	case pollResult:
		m.busy, m.pollError = false, msg.err
		if msg.err != nil {
			return m, nil
		}
		previous := m.selectedEntry(m.visible())
		m.snapshot, m.rows = msg.snapshot, msg.snapshot.entries()
		if len(m.expanded) != 0 {
			expanded := make(map[string]bool)
			for _, task := range m.rows {
				if m.expanded[task.Key] && len(task.Jobs) != 0 {
					expanded[task.Key] = true
				}
			}
			m.expanded = expanded
		}
		rows := m.visible()
		if !m.selectKey(rows, previous.Key) {
			m.selected = min(m.selected, max(0, len(rows)-1))
			if previous.ParentKey != "" {
				m.selectKey(rows, previous.ParentKey)
			}
		}
		alerts := m.completed.update(m.snapshot.At, flatEntries(m.rows))
		if m.native && len(alerts) > 0 {
			ctx := m.client.ctx
			host := m.host
			return m, func() tea.Msg {
				var err error
				for _, row := range alerts {
					title := "GPT Bridge · " + row.Group + statusText(row.Status)
					body := clean(row.Title + " · " + host)
					err = errors.Join(err, notify(ctx, title, body))
				}
				return notificationResult{err}
			}
		}
	case notificationResult:
		m.notifyError = msg.err
	}
	return m, nil
}

func run(ctx context.Context, args []string) error {
	flags := flag.NewFlagSet("gpt-bridge-terminal", flag.ContinueOnError)
	host := flags.String("host", "", "现有 SSH 主机别名，如 58")
	launcher := flags.String("launcher", "", "可选的旧 Console 启动器名称")
	local := flags.String("local", "", "在当前主机启动 Console 的绝对路径")
	interval := flags.Duration("interval", 5*time.Second, "轮询间隔")
	once := flags.Bool("once", false, "读取一次快照并输出文本")
	quiet := flags.Bool("no-notify", false, "关闭 macOS 通知")
	testNotification := flags.Bool("test-notification", false, "向 macOS 通知中心发送测试通知")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if flags.NArg() != 0 {
		return errors.New("请通过 --host 指定 SSH 别名")
	}
	if *testNotification {
		if err := notify(ctx, "GPT Bridge", "任务完成通知测试"); err != nil {
			return err
		}
		fmt.Println("已调用 macOS 通知中心")
		return nil
	}
	if (*host == "") == (*local == "") {
		return errors.New("请指定 --host SSH_ALIAS 或 --local ABSOLUTE_PATH")
	}
	if *interval < time.Second {
		return errors.New("轮询间隔至少为 1s")
	}

	var command []string
	label := *host
	if *local != "" {
		if !filepath.IsAbs(*local) {
			return errors.New("--local 需要绝对路径")
		}
		command, label = []string{*local}, "本机"
	} else {
		var err error
		command, err = sshArgs(*host, *launcher)
		if err != nil {
			return err
		}
	}
	ctx, cancel := context.WithCancel(ctx)
	c := &client{ctx: ctx, argv: command}
	defer func() { cancel(); c.close() }()
	if *once {
		s, err := c.snapshot()
		if err != nil {
			return err
		}
		for _, row := range flatEntries(s.entries()) {
			fmt.Printf("%s  %s  %s  %s\n", row.Group, statusText(row.Status), clean(row.Title), clean(row.Key))
		}
		return nil
	}
	m := &dashboard{client: c, host: label, interval: *interval, native: runtime.GOOS == "darwin" && !*quiet,
		width: 80, height: 24}
	_, err := tea.NewProgram(m, tea.WithContext(ctx), tea.WithAltScreen()).Run()
	if ctx.Err() != nil {
		return nil
	}
	return err
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	if err := run(ctx, os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
