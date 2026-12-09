---
name: status
description: Check the foreground Cohorted.ai listener status.
disable-model-invocation: true
---

Use `/cohorted-status` to report the current chat listener’s fixed state. `ready` means the worker confirmed its lease and replay. An optional tenant argument checks the default foreground state directory when no chat listener is active.

Availability or a preview never authorizes a reply or another shared write. Call no tools for a status result.
