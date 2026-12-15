package main

import (
	"context"
	"errors"
	"fmt"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

func active(status string) bool {
	return status == "queued" || status == "running" || status == "starting" || status == "cancelling"
}

func terminal(status string) bool {
	switch status {
	case "succeeded", "failed", "cancelled", "interrupted", "timed_out", "abandoned":
		return true
	}
	return false
}

func statusText(status string) string {
	switch status {
	case "queued":
		return "排队"
	case "running", "starting":
		return "运行中"
	case "cancelling":
		return "取消中"
	case "succeeded":
		return "已完成"
	case "failed":
		return "失败"
	case "cancelled":
		return "已取消"
	case "interrupted", "abandoned":
		return "已中断"
	case "timed_out":
		return "超时"
	default:
		return "未知"
	}
}

type completions struct {
	last time.Time
	seen map[string]string
}

func (c *completions) update(at time.Time, rows []entry) []entry {
	if !at.After(c.last) {
		return nil
	}
	var alerts []entry
	if c.seen == nil {
		c.seen = make(map[string]string)
	}
	for _, row := range rows {
		prior, seen := c.seen[row.Key]
		finished := row.Finished
		if finished.IsZero() {
			finished = row.Updated
		}
		if !c.last.IsZero() && terminal(row.Status) &&
			(active(prior) || (!seen && finished.After(c.last))) {
			alerts = append(alerts, row)
		}
		if active(row.Status) || terminal(row.Status) {
			c.seen[row.Key] = row.Status
		}
	}
	c.last = at
	return alerts
}

const notification = `on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run`

func notify(ctx context.Context, title, body string) error {
	if runtime.GOOS != "darwin" {
		return errors.New("macOS 原生通知需要在 Mac 的图形会话中运行")
	}
	ctx, cancel := context.WithTimeout(ctx, 6*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/usr/bin/osascript", "-", title, body)
	cmd.Stdin = strings.NewReader(notification)
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("macOS 通知命令执行失败: %w", err)
	}
	return nil
}
