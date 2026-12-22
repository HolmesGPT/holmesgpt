# Slash Commands

Slash commands provide special actions in HolmesGPT's interactive mode. Type any command with a leading `/` to execute it.

## Built-in Commands

| Command | Description |
|---------|-------------|
| `/help` | Show all available commands and their descriptions |
| `/config` | Open the interactive toolset configuration editor |
| `/exit` | Exit interactive mode and return to shell |
| `/clear` | Clear conversation history and start fresh |
| `/tools` | Show available toolsets and their status |
| `/context` | Display token usage and context size information |
| `/auto` | Toggle automatic display of tool outputs |
| `/last` | Show tool outputs from the most recent AI response |
| `/show [number\|text]` | View specific tool output in scrollable modal |
| `/run <command>` | Execute shell command and optionally share with AI |
| `/shell` | Start interactive shell session |

## Command Details

### `/help`
Displays all available slash commands and their descriptions.

```
User: /help
```

### `/config`
Opens an interactive editor for enabling and configuring toolsets.

```
User: /config
```

### `/exit`
Exits the interactive session and returns to your shell. Alternative: press `Ctrl+C` twice.

```
User: /exit
```

### `/clear`
Clears all conversation history and starts fresh. Useful when switching topics or when context becomes too large.

```
User: /clear
```

### `/tools`
Lists all toolsets and their current status, with the error for each one that failed its checks.

```
User: /tools
┏━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Name               ┃ Status   ┃ Type     ┃ Path ┃ Error                        ┃
┡━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ grafana/dashboards │ disabled │ built-in │      │                              │
│ kubernetes/core    │ enabled  │ built-in │      │                              │
│ prometheus/metrics │ enabled  │ built-in │      │                              │
│ kubernetes/logs    │ enabled  │ built-in │      │                              │
│ argocd/core        │ failed   │ built-in │      │ Environment variable         │
│                    │          │          │      │ ARGOCD_AUTH_TOKEN was not    │
│                    │          │          │      │ set                          │
└────────────────────┴──────────┴──────────┴──────┴──────────────────────────────┘
```

### `/context`
Displays detailed information about token usage and context size.

```
User: /context
Conversation Context:
  Context used: 15,061 / 200,000 tokens (7.5%)
  Space remaining: 120,939 for input (60.5%) + 64,000 reserved for output (32.0%)
  Token breakdown:
    system prompt: 8,250 tokens (54.8%)
    user messages: 421 tokens (2.8%)
    assistant replies: 1,156 tokens (7.7%)
    tool responses: 5,234 tokens (34.8%)
      fetch_pod_logs: 2,341 tokens (44.7%) from 1 tool calls
      bash: 1,893 tokens (36.2%) from 3 tool calls
      kubernetes_jq_query: 1,000 tokens (19.1%) from 1 tool calls
```

### `/auto`
Controls whether tool outputs are automatically shown after each AI response. When disabled, use `/last` to view outputs.

```
User: /auto
Auto-display of tool outputs enabled.
```

### `/last`
Displays all tool outputs from the most recent AI response. Useful when auto-display is off or to review outputs again.

```
User: /last
```

### `/show [number|text]`
Opens a scrollable modal to view full tool output. You can specify outputs by:
- Number: `/show 3` (shows 3rd tool output)
- Text: `/show kubectl describe` (shows the first tool output whose description contains that text; for `bash`, the description is the first 200 characters of the command)

```
User: /show 1
User: /show kubectl describe
```

#### Modal Navigation
- `j`/`k` or ↑/↓ - Move up/down
- `g`/`G` - Go to top/bottom
- `d`/`u` or PgDn/PgUp - Half page down/up
- `f`/`b` - Full page down/up
- `w` - Toggle word wrap
- `q` or Esc - Close modal

### `/run <command>`
Runs a shell command and optionally shares the output with the AI.

```
User: /run kubectl get pods -n production
Running: kubectl get pods -n production
✓ Command succeeded (exit code: 0)
╭─ Command Output ───────────────────────────────────────────────────────────────╮
│                                                                                │
│  NAME                               READY   STATUS             RESTARTS   AGE  │
│  payment-service-7b9c5d4-xyz        0/1     CrashLoopBackOff   12         38m  │
│  frontend-6d4cf56-abc               1/1     Running            0          2d   │
│                                                                                │
│                                                                                │
╰────────────────────────────────────────────────────────────────────────────────╯
Share ran a command with LLM? (Y/n): y
Optional comment/question (press Enter to skip): why are some pods in CrashLoopBackOff?
```

### `/shell`
Starts an interactive shell session. When you exit, you can share the entire session with the AI.

```
User: /shell
Starting interactive shell. Type 'exit' to return to HolmesGPT.
Shell session will be recorded and can be shared with LLM when you exit.
$ kubectl logs failing-pod-xyz
$ kubectl describe pod failing-pod-xyz
$ exit
Shell session ended.
Share had an interactive shell session with LLM? (Y/n): y
Optional comment/question (press Enter to skip): The pod keeps failing with OOM errors
```
