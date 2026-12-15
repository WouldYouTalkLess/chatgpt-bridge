package main

import (
	"fmt"
	"strings"
	"time"

	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/ansi"
)

var (
	accent = lipgloss.AdaptiveColor{Light: "#08655D", Dark: "#55D9C5"}
	dim    = lipgloss.AdaptiveColor{Light: "#526277", Dark: "#9EACC0"}
	rule   = lipgloss.AdaptiveColor{Light: "#B4C2CB", Dark: "#415568"}
	green  = lipgloss.AdaptiveColor{Light: "#1B6C45", Dark: "#82DDAD"}
	amber  = lipgloss.AdaptiveColor{Light: "#885300", Dark: "#F8C571"}
	red    = lipgloss.AdaptiveColor{Light: "#A82C47", Dark: "#FF9AAB"}

	brand = lipgloss.NewStyle().Bold(true).
		Foreground(lipgloss.AdaptiveColor{Light: "#FFFFFF", Dark: "#072C28"}).
		Background(lipgloss.AdaptiveColor{Light: "#08655D", Dark: "#55D9C5"})
	muted    = lipgloss.NewStyle().Foreground(dim)
	heading  = lipgloss.NewStyle().Bold(true).Foreground(accent)
	strong   = lipgloss.NewStyle().Bold(true)
	selected = lipgloss.NewStyle().Bold(true).
			Foreground(lipgloss.AdaptiveColor{Light: "#103B38", Dark: "#D8FFF9"}).
			Background(lipgloss.AdaptiveColor{Light: "#D7F3EF", Dark: "#173E46"})
	card = lipgloss.NewStyle().Border(lipgloss.RoundedBorder()).BorderForeground(rule).Padding(0, 1)
)

func colored(s string, fg lipgloss.AdaptiveColor) string {
	return lipgloss.NewStyle().Foreground(fg).Render(s)
}

func clip(s string, width int) string {
	if width <= 0 {
		return ""
	}
	return ansi.Truncate(s, width, "…")
}

func fill(s string, width int) string {
	s = clip(s, width)
	return s + strings.Repeat(" ", max(0, width-ansi.StringWidth(s)))
}

func spread(left, right string, width int) string {
	w := ansi.StringWidth(right)
	if w == 0 || width-w < 10 {
		return clip(left, width)
	}
	return fill(left, width-w-2) + "  " + right
}

func clock(t time.Time) string {
	if t.IsZero() {
		return "—"
	}
	return t.Local().Format("15:04:05")
}

func tone(status string) lipgloss.AdaptiveColor {
	switch status {
	case "running", "starting":
		return accent
	case "queued", "cancelling":
		return amber
	case "succeeded":
		return green
	case "failed", "interrupted", "abandoned", "timed_out":
		return red
	default:
		return dim
	}
}

func (m *dashboard) View() string {
	// Leave the last column free so a full-width line never wraps in the terminal.
	width, height := max(1, m.width-1), max(1, m.height)
	state, stateColor := "○ 连接中", amber
	switch {
	case m.pollError != nil && !m.snapshot.At.IsZero():
		state, stateColor = "● 重连中 · 上次快照", amber
	case m.pollError != nil:
		state, stateColor = "● 连接异常", red
	case !m.snapshot.At.IsZero():
		state, stateColor = "● 已连接", green
	}
	host := clean(m.host)
	header := brand.Render(" GPT BRIDGE ") + "  " + muted.Render(host)
	if width < 24 {
		header = heading.Render("Bridge") + "  " + muted.Render(host)
	}
	if height == 1 {
		return spread(header, colored(state, stateColor), width)
	}
	if height == 2 {
		return clip(header, width) + "\n" + clip(colored(state, stateColor), width)
	}
	lines := []string{spread(header, colored(state, stateColor), width)}

	summary := muted.Render("活动任务 ") + strong.Render(fmt.Sprint(m.snapshot.TaskCount)) +
		muted.Render("    后台作业 ") + strong.Render(fmt.Sprint(m.snapshot.JobCount))
	if width < 29 {
		summary = fmt.Sprintf("任务 %d · 作业 %d", m.snapshot.TaskCount, m.snapshot.JobCount)
	}
	stamp := ""
	if !m.snapshot.At.IsZero() {
		stamp = muted.Render("更新 " + clock(m.snapshot.At))
	}
	lines = append(lines, spread(summary, stamp, width))
	if m.pollError != nil && height >= 9 {
		lines = append(lines, clip(colored("连接异常 · "+clean(m.pollError.Error()), amber), width))
	}
	if m.notifyError != nil && height >= 11 {
		lines = append(lines, clip(colored("通知失败 · "+clean(m.notifyError.Error()), red), width))
	}
	if height >= 12 {
		lines = append(lines, "")
	}

	rows := m.visible()
	current := min(max(0, m.selected), max(0, len(rows)-1))
	footer := "↑↓ 选择  ↵ 展开/收起  a 筛选"
	if width < 34 {
		footer = "↑↓  ↵ 作业  a 筛选"
	}
	if width >= 55 {
		footer += "  r 刷新"
	}
	footer = muted.Render(footer + "  q 退出")

	bodyHeight := height - len(lines) - 1
	var body string
	switch {
	case len(rows) != 0 && width >= 96 && bodyHeight >= 8:
		detailsWidth := min(43, width/3)
		list := m.renderList(rows, current, width-detailsWidth-3, bodyHeight)
		body = lipgloss.JoinHorizontal(lipgloss.Top, list, "   ",
			renderDetails(rows[current], detailsWidth, bodyHeight))
	case len(rows) != 0 && rows[current].Activity != nil && width >= 28 && bodyHeight >= 12:
		details := renderDetails(rows[current], width, min(12, bodyHeight-4))
		body = m.renderList(rows, current, width, bodyHeight-lipgloss.Height(details)-1) + "\n\n" + details
	case len(rows) != 0 && width >= 38 && bodyHeight >= 14:
		details := renderDetails(rows[current], width, 7)
		body = m.renderList(rows, current, width, bodyHeight-lipgloss.Height(details)-1) + "\n\n" + details
	default:
		body = m.renderList(rows, current, width, bodyHeight)
	}
	if bodyHeight > 0 {
		bodyLines := strings.Split(body, "\n")
		lines = append(lines, bodyLines[:min(bodyHeight, len(bodyLines))]...)
	}
	for len(lines) < height-1 {
		lines = append(lines, "")
	}
	return strings.Join(append(lines, clip(footer, width)), "\n")
}

func (m *dashboard) renderList(rows []entry, current, width, height int) string {
	if height <= 0 {
		return ""
	}
	filter := "全部"
	if m.activeOnly {
		filter = "进行中"
	}
	if m.snapshot.Truncated && !m.activeOnly && width >= 38 {
		filter = "最近"
	}
	label := fmt.Sprintf("%s · %d", filter, len(m.visibleTasks()))
	lines := []string{spread(heading.Render("任务"), muted.Render(label), width)}
	if len(rows) == 0 && height > 1 {
		message := "当前没有任务"
		if m.snapshot.At.IsZero() {
			message = "等待 Bridge 快照"
		} else if m.activeOnly {
			message = "当前没有进行中的任务或后台作业"
		}
		return strings.Join(append(lines, clip(muted.Render(message), width)), "\n")
	}

	withTime := width >= 56
	jobsWidth := 0
	for _, row := range rows {
		if width >= 30 && len(row.Jobs) != 0 {
			jobsWidth = 6
			break
		}
	}
	if height >= 4 && width >= 27 {
		captions := "    " + fill("状态", 9) + fill("作业", jobsWidth) + "名称"
		if withTime {
			captions = spread(captions, "最近活动", width)
		}
		lines = append(lines, muted.Render(clip(captions, width)), colored(strings.Repeat("─", width), rule))
	}
	slots := max(0, height-len(lines))
	start := max(0, min(current-slots/2, len(rows)-slots))
	if slots > 1 && current+1 < len(rows) && current+1 >= start+slots &&
		m.expanded[rows[current].Key] {
		start = current + 2 - slots
	}
	for i := start; i < min(start+slots, len(rows)); i++ {
		row := rows[i]
		lines = append(lines, renderRow(row, width, i == current, m.expanded[row.Key], withTime, jobsWidth))
	}
	return strings.Join(lines, "\n")
}

func renderRow(row entry, width int, focused, expanded, withTime bool, jobsWidth int) string {
	pointer := "  "
	if focused {
		pointer = "› "
	}
	switch {
	case row.ParentKey != "":
		pointer += "  ↳ "
	case expanded:
		pointer += "▾ "
	case len(row.Jobs) > 0:
		pointer += "▸ "
	default:
		pointer += "  "
	}
	status, title := statusText(row.Status), clean(row.Title)
	statusWidth := 9
	if width < 27 {
		statusWidth = 7
	}
	jobs := ""
	if len(row.Jobs) > 0 {
		jobs = fmt.Sprint(len(row.Jobs))
	}
	jobs = fill(jobs, jobsWidth)
	titleWidth := width - ansi.StringWidth(pointer) - statusWidth - jobsWidth
	timestamp := ""
	if withTime {
		timestamp = "  " + fill(clock(row.Updated), 8)
		titleWidth -= 10
	}
	status = fill(status, statusWidth)
	if focused {
		return selected.Render(fill(pointer+status+jobs+fill(title, titleWidth)+timestamp, width))
	}
	return clip(pointer+colored(status, tone(row.Status))+muted.Render(jobs)+
		fill(title, titleWidth)+muted.Render(timestamp), width)
}

func wrappedLines(text string, width, limit int) []string {
	lines := strings.Split(ansi.Hardwrap(clean(text), width, false), "\n")
	if len(lines) > limit {
		lines = lines[:limit]
		lines[limit-1] = clip(lines[limit-1]+"…", width)
	}
	return lines
}

func (t toolUpdate) label() string {
	name := "工具"
	switch t.Type {
	case "commandExecution":
		name = "执行命令"
	case "fileChange":
		name = "修改文件"
	case "webSearch":
		name = "搜索网页"
	case "mcpToolCall":
		name = "调用 MCP 工具"
	case "dynamicToolCall":
		name = "调用工具"
	case "imageView":
		name = "查看图片"
	}
	switch t.Phase {
	case "started":
		return "开始 · " + name
	case "completed":
		return "结束 · " + name
	default:
		return name
	}
}

func renderDetails(row entry, width, height int) string {
	inner := width - card.GetHorizontalFrameSize()
	label := heading.Render("选中" + clean(row.Group))
	lines := []string{spread(label, colored(statusText(row.Status), tone(row.Status)), inner)}
	maxTitle := 2
	if height >= 10 {
		maxTitle = 4
	}
	if row.Activity != nil {
		maxTitle = 1
	}
	for _, line := range wrappedLines(row.Title, inner, maxTitle) {
		lines = append(lines, strong.Render(line))
	}
	if activity := row.Activity; activity != nil {
		if tool := activity.Tool; tool != nil {
			lines = append(lines, spread(heading.Render("最近工具"), muted.Render(clock(tool.At)), inner))
			lines = append(lines, clip(tool.label(), inner))
		}
		if message := activity.Message; message != nil {
			lines = append(lines, spread(heading.Render("公开进展"), muted.Render(clock(message.At)), inner))
			limit := min(4, max(1, height-2-len(lines)))
			lines = append(lines, wrappedLines(message.Text, inner, limit)...)
		}
	}
	project := clean(row.Project)
	if project == "" {
		project = "—"
	}
	lines = append(lines, clip(muted.Render("项目  ")+project, inner))
	if height >= 9 {
		when := "更新  " + clock(row.Updated)
		if !row.Finished.IsZero() {
			when = "结束  " + clock(row.Finished)
		}
		lines = append(lines, muted.Render(when))
	}
	_, id, _ := strings.Cut(clean(row.Key), ":")
	id = strings.TrimSpace(id)
	if id != "" {
		lines = append(lines, strings.Split(muted.Render(ansi.Hardwrap(id, inner, false)), "\n")...)
	}
	return card.Width(inner).Render(strings.Join(lines[:min(height-2, len(lines))], "\n"))
}
