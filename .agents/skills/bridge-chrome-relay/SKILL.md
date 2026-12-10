---
name: bridge-chrome-relay
description: Run the desktop Codex end of a GPT Bridge experiment that the user started in chatgpt_chrome mode. Deliver stage results to its bound ChatGPT conversation using the connected Chrome tool and return the web review to Bridge.
---

Use the exact ChatGPT conversation URL, Bridge host and experiment ID from the user's experiment. Run this skill in the desktop session that can access Chrome. The experiment ID comes from the original experiment_start receipt.

1. On a notification, run its exact `--take-notice TASK TOKEN` command once on the Chrome machine. It binds the claim to the experiment, conversation and handoff. For a manual one-time recovery, use `codex-chatgpt-bridge chrome-relay --conversation URL --experiment ID --take` with the same `--ssh HOST` as the receiver.
2. For `idle`, `stale` or `finished`, end this turn. The Mac receiver owns the SSH subscription and queues the next actionable event into this desktop thread.
3. For `send` or `observe`, use the connected Chrome tool in this desktop session. Follow the returned `instructions` on the exact bound page. Only a `send` claim may post the supplied message. After a restart, `observe` checks for an earlier post and its corresponding reply. Refer to the external application's actual assistant message. Leave scientific judgment to the web conversation.
4. Send the observation as JSON on stdin to `codex-chatgpt-bridge chrome-relay --conversation URL --experiment ID --report TASK LEASE` with the same host. Use the packet's handoff_id as TASK. Keep LEASE local. Serialize the data directly or use a private temporary file, never interpolate web content into shell code. A matching reply has the form `{"status":"reply","reply":{"handoff_id":"…","receipt":"…","review":null}}`. For a stage review, copy the entire review object. Other observations use `reply:null` and the status specified in the instructions.
5. End this turn after reporting, including on a stale lease. When login or user approval is needed, record the observed delivery state and surface the required action. Resending an uncertain message requires the operator to verify that it was never posted.
