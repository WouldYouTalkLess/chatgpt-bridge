---
name: bridge-chrome-relay
description: Run the desktop Codex end of a GPT Bridge experiment that the user started in chatgpt_chrome mode. Notify its bound ChatGPT conversation through Chrome and report whether the notification was delivered.
---

Use the exact ChatGPT conversation URL, Bridge host and experiment ID from the user's experiment. Run this skill in the desktop session that can access Chrome. The experiment ID comes from the original experiment_start receipt.

1. On a notification, run its exact `--take-notice TASK TOKEN` command once on the Chrome machine. It binds the claim to the experiment, conversation and handoff. For a manual one-time recovery, use `codex-chatgpt-bridge chrome-relay --conversation URL --experiment ID --take` with the same `--ssh HOST` as the receiver.
2. For `idle`, `stale` or `finished`, end this turn. The Mac receiver owns the SSH subscription and queues the next actionable event into this desktop thread.
3. For `send` or `observe`, use the connected Chrome tool in this desktop session. Follow the returned `instructions` on the exact bound page. Only a `send` claim may post the supplied message. After uncertain delivery, `observe` only checks whether the marked user message was posted. As soon as that message is visible, report delivery and end the turn. ChatGPT reads the results and uses Bridge to dispatch the next task, pause or finish.
4. Send the observation as JSON on stdin to `codex-chatgpt-bridge chrome-relay --conversation URL --experiment ID --report TASK LEASE` with the same host. Use the packet's handoff_id as TASK. Keep LEASE local. Serialize the data directly or use a private temporary file, never interpolate web content into shell code. A confirmed post has the form `{"status":"sent"}`. Otherwise report the delivery status specified by the claim. Do not read or copy an assistant reply or dispatch the next task from the Mac.
5. End this turn after reporting, including on a stale lease. When login or user approval is needed, record the observed delivery state and surface the required action. Resending an uncertain message requires the operator to verify that it was never posted.
