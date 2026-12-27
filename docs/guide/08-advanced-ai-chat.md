# 8. AI Chat

[← AI Test Generation](07-ai-test-generation.md) · **AI Chat** · [Next: Code Map →](09-code-map.md)

---

![AI Chat](../../Media/images/advanced_ai_chat.png)

The **AI Chat** view lets you ask questions about your firmware and get answers grounded in the *actual* C source, not guesses. The agent reads the code with read-only tools, and every function or `file.c:123` it mentions is a link that opens the code next to the chat.

> 💡 **Preferences → Tutorials → AI Chat assistant** walks through it interactively.

## What you need

- A connected AI account (set up in **Preferences → AI Settings**, the same accounts as [AI Generation](07-ai-test-generation.md)).
- The release's **source imported** (Release Manager), so the agent can read the code.
- Optionally, a **Code Map and mind map** for the release (Code Map tab): the agent then knows the structure before it opens files. Rebuild them after the call-tree or mind-map changes of V3.3.0.

## The layout

Laid out like VS Code:

- **Left — explorer:** **Files** (the release's source tree), **Functions** (filterable) and **Chats** (this project's saved conversations).
- **Middle — the code:** files open in tabs, read-only, with the referenced lines highlighted. Select code and press **Ask about selection** to put it in the chat box.
- **Right — the agent:** the conversation, the credits bar, and the composer with the agent, model, effort and context pickers.

Drag the borders between the panes to resize them.

## Answers

Answers are rendered Markdown with tables and highlighted code blocks (with **Copy**). A function name in backticks, a `Name()` call or a `path/file.c:123` reference becomes a link: click it to open the file and highlight the function or lines. Each answer lists the **tools it used** (search, file reads, function look-ups). Click a read file or a function there to open it.

| Tool | What it does |
|------|--------------|
| `find_symbols` | Finds functions, variables, struct fields, enum constants, macros, types and ports from plain words, such as "window pinch current limit" |
| `get_function` | A function's code with line numbers, its callers and calls, the variables it reads and writes, and its port. Up to 5 functions at once |
| `find_references` | Every place a name is used, by function: written, read, called, defined |
| `get_call_graph` | Callers or callees of a function as a tree (Code Map) |
| `get_ports` | The architecture ports of every model and what each is matched to |
| `search_code` | Text or regular-expression search, in everything or one file or folder. Generated files come last |
| `read_file` / `list_files` | Read up to 300 lines of a file at a time / list files |
| `get_mind_map`, `get_requirements`, `get_diff` | The per-model index, the imported requirements and the stored diff. Offered only when there is one and it isn't already in the prompt |

Every tool is read-only and confined to the release's stored source. Results are kept short enough for the model's context window, so one huge generated file can't fill it.

A question can take up to 80 lookups. At that limit the agent answers from what it has found so far and says what it couldn't check. In a long search, the oldest results are removed from the conversation when the context window fills up.

An agent with its own list of tools keeps that list: tick the new tools in **⚙** to let it use them.

## Models, effort and context

- **Model:** every configured account's models in one list. The chat remembers the last model and settings (per account too) across restarts.
- **Effort:** shown for models that reason (Copilot's reasoning models, OpenAI o-series/GPT-5, Claude 4+, Gemini 2.5+, Ollama thinking models).
- **Context:** for Ollama, the context window the model runs with (`num_ctx`). The first choice is the size set for the model on the server, and shows that size. To use another one, pick it here for the chat, or in **Preferences → AI Settings** for every chat. A model with no size of its own gets the server's default, or 16k when that is smaller or not known yet. A larger window needs more GPU memory, and filling it takes a slow server many minutes. For other accounts, a cap on how much of the model's window the chat may fill. When the conversation outgrows it, the oldest messages are left out, and the answer says so.
- **⋯ settings:** turn the code tools or the mind map off, pick the mind map's scope (this model / whole project), and cap the answer length.

The ring next to **Send** shows how much of the context window the next request fills: rules and agent, mind map, tool definitions and conversation (hover for the split). While the agent works, it shows what the provider really counted, tool results included. The estimate adjusts to each model after its first answer.

## Credits

The bar under the chat title shows the account's balance. For **GitHub Copilot**, that's the chat credits left this month and the reset date (**⟳** refreshes). OpenAI, Anthropic and Gemini are billed per token, and self-hosted Ollama/vLLM cost nothing. **This chat** and each answer show what they used:

- **Credits:** what Copilot reported for each request. When it doesn't report a cost, the change in your balance is shown instead, marked **≈**, because it can include use elsewhere at the same time.
- **Tokens:** `8.6k new + 23k cached in · 775 out`. The agent sends the conversation again after every lookup. The part the provider still had in its cache costs a fraction of new input, so it is counted apart.
- **Requests:** how many times the model was called.

## Chat history

Every conversation is saved automatically, per project and per user. Chats are encrypted in your app-data folder, not in the `.arch`, so they work in read-only projects and colleagues don't see them. Open, rename (double-click) or delete chats in **Chats**; **＋ New** starts a fresh one. A chat reopens with the model and agent it last used.

## Editing, rolling back and retrying

Hover a message for its actions:

- **✎ Edit** on a prompt: change it, optionally pick another model, and send. The prompt and everything after it are replaced.
- **⟲ Roll back to here:** remove the prompt and everything after it. Its text goes back into the box.
- **↻ Retry** on an answer: ask the same question again, or pick **another model** from the menu next to it.

## Agents and rules

Agents and rules are set up the way VS Code's Copilot sets them up (**⚙** next to the agent picker):

- **Agents** (`.agent.md`): a name, a description, instructions, the tools it may use and an optional preferred model, which is picked when you choose the agent. The built-in agents are *Ask*, *Test Engineer* and *Code Reviewer*.
- **Rules** (`.instructions.md`): text added to every request, or only when the file open in the editor matches the rule's `applyTo` globs (e.g. `**/*.c`). **Project rules** apply to every agent (VS Code's `copilot-instructions.md`).

Agents and rules are saved in the project, so everyone on it shares them. **Import from folder…** reads a checkout's `.github/agents`, `.github/chatmodes`, `.github/instructions`, `copilot-instructions.md` and `AGENTS.md`. **Export to folder…** writes them back in the same layout.

---

[← AI Test Generation](07-ai-test-generation.md) · [Guide home](README.md) · [Next: Code Map →](09-code-map.md)
