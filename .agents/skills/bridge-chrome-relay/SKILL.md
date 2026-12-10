---
name: bridge-chrome-relay
description: Run the desktop Codex end of a GPT Bridge experiment that the user started in chatgpt_chrome mode. Deliver stage results to its bound ChatGPT conversation using the connected Chrome tool and return the web review to Bridge.
---

Use the exact ChatGPT conversation URL, Bridge host and experiment ID from the user's experiment. Run this skill in the desktop session that can access Chrome. The experiment ID comes from the original experiment_start receipt.

1. On the Chrome machine run `codex-chatgpt-bridge chrome-relay --conversation URL --experiment ID --take`. Add `--ssh HOST` for a remote Bridge. Use the same arguments on subsequent calls.
2. If the action is `idle`, wait 30 seconds and poll again. If it is `finished`, report the supplied status and end the relay. While the experiment is active, keep polling through executor and background job turns.
3. For `send` or `observe`, use the connected Chrome tool in this desktop session. Follow the returned `instructions` on the exact bound page. Only a `send` claim may post the supplied message. After a restart, `observe` checks for an earlier post and its corresponding reply. Refer to the external application's actual assistant message. Leave scientific judgment to the web conversation.
4. Send the observation as JSON on stdin to `codex-chatgpt-bridge chrome-relay --conversation URL --experiment ID --report TASK LEASE` with the same host. Use the packet's handoff_id as TASK. Keep LEASE local. Serialize the data directly or use a private temporary file, never interpolate web content into shell code. A matching reply has the form `{"status":"reply","reply":{"handoff_id":"…","receipt":"…","review":null}}`. For a stage review, copy the entire review object. Other observations use `reply:null` and the status specified in the instructions.
5. Poll again after reporting. A stale lease requires a new claim. When browser login or a user approval is needed, record the observed delivery state, hand off the specific user action, and resume from a new claim. Resending an uncertain message requires the operator to verify that it was never posted.
