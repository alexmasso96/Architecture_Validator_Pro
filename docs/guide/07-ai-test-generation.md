# 7. AI Test Generation

[← Collaboration & Safety](06-collaboration-and-safety.md) · **AI Test Generation** · [Next: AI Chat →](08-advanced-ai-chat.md)

---

![AI Test Generation](../../Media/images/ai_test_generation.png)

The [Test Design](05-test-case-design.md) view produces the *high-level* test cases. The **AI Generation** view takes those a step further: for each high-level case, an AI model reads your real firmware and writes the detailed **low-level** test steps, following your rules. It looks things up with the same read-only code tools as [AI Chat](08-advanced-ai-chat.md): the functions under test and their conditions, the variables and limits behind them, who calls them and how often, and the port.

> 💡 **Preferences → Tutorials → AI test generation** is an interactive walkthrough of the flow below.

## Connecting a provider

AI keys and self-hosted endpoints are linked once per machine in **Preferences → AI Settings**. You only need one provider:

| Provider | What you need | Notes |
|---|---|---|
| **GitHub Copilot** | A GitHub account with active Copilot | Device-flow sign-in (authorize a code at github.com/login/device — no manual token). Serves Claude/GPT models *through* Copilot. |
| **Anthropic (Claude)** | An API key from console.anthropic.com | Direct, billed to your account. |
| **OpenAI** | An API key from platform.openai.com | Direct. |
| **Google Gemini** | An API key from aistudio.google.com | Direct. |
| **Ollama** (self-hosted) | An Ollama server, on this machine or the network | Enter its base URL (default `http://localhost:11434`). Models are listed live from the server. The context size set on the server for each model is used; enter one under **Context** to use that size for every model instead. |
| **vLLM** (self-hosted) | A vLLM OpenAI-compatible server | Enter its base URL (default `http://localhost:8000`) and, only if the server was started with `--api-key`, the key. Models and their context lengths come from the server. If you have the .json file that Copilot CLI uses for your own model servers, **Import Copilot CLI file…** fills in the address, tool calling and effort levels. A key in the file isn't imported; enter it by hand. |

> **Self-hosted servers keep your source in-house.** With Ollama or vLLM, prompts — including source code and the mind map — go only to the server you configure, never to a cloud service. **Save & test** checks the connection and lists the available models.
>
> - **Native tool calling** is off by default; the agent then uses a text-based fallback that works with any model. Turn it on only if the model supports function calling and (for vLLM) the server was started with `--enable-auto-tool-choice --tool-call-parser …` — otherwise the server rejects the request.
> - **Use network proxy** is off by default: the app connects to the server directly, which is right for a server on this machine or the company LAN. Turn it on only if the server is reachable solely through the proxy configured in **Preferences → Network**.

> **Where are my keys stored?** Encrypted, on **this computer only**, in a `credentials.aikeys` file in your user config dir — never inside the `.arch` project and never in plain text. Configure once and it works across all your projects. Unconfigured providers are flagged in the view so you don't get stuck.

> **Copilot in a managed company?** Sign-in is account-based, so any Copilot-entitled account should work — but some organizations block third-party OAuth, enforce SSO, or firewall the endpoint. If sign-in fails, that's usually why; use a direct API key as a fallback.

## The layout

A config bar across the top picks the **Provider**, **Model**, and a **diff-base** release. Below it:

- **Left** — the **Generation Prompt** and **Rules** (both saved in the project, so every run is consistent and shared with anyone who opens it), and the **Code Mind Map** section.
- **Right** — the **Test Cases** panel and a streaming **console**.

## The code mind map (grounding)

The mind map is the AI's starting point: a compact, structured index of the release's C source (signatures, call/data-flow relationships, requirement traces). Build it once with **Generate Mind Map** — it indexes the source **locally, with no AI tokens**, and caches it in the project keyed per (model, release). Regenerate after the source changes. The AI gets the map of the model the design file names, and fetches the code itself on demand with the tools. The same mind map powers [AI Chat](08-advanced-ai-chat.md) and the [Code Map](09-code-map.md).

## The overnight queue

A small model on your own server can need minutes per test case. Put the work in the **overnight queue** and read the results in the morning:

1. In AI Generation, choose the test cases and click **☾ Add to queue**. In [Target Tests](15-target-tests.md#the-ai), write a question and click **☾** next to Send. A list with `- ` in front of each line becomes one entry per line.
2. Click **☾ Queue** in the title bar, and choose **Start now** or a time.
3. Set when it has to **stop at the latest**, for example when colleagues need the bench. What's finished by then is kept. With Copilot you can also set a credit limit.

Keep the app and the project open. The app keeps the computer awake, but closing a laptop's lid still puts it to sleep.

In the morning, the same window shows every answer, what the AI looked up, and what it used. **Save as .md** writes everything to one file in the *Test Case Design* folder, next to the project.

A few things to know:

- **One entry that fails doesn't stop the others.** When the AI's server doesn't answer, the app tries again after 1, 5 and 15 minutes.
- **On the target, the AI never flashes from the queue.** It writes variables only if *Allow memory writes* was on when you added the entry. **☾ Queue approved** runs your target tests, but only those that are still approved then.
- **The AI is told that nobody can answer**, so it makes a decision and says what it assumed.
- **If the app is closed while the queue runs**, the unfinished entries wait again. Start the queue again yourself.
- The queue is yours alone. It's kept encrypted on this computer and isn't part of the project.

## Generating low-level tests

1. Pick a **Provider** and **Model**.
2. Make sure the release has its **source** imported, and that the **Code Mind Map** is built. Without source or a Code Map, the tests are written from the test cases alone, and the console says so.
3. **Choose an HLT** design file (`.md`) and tick **which test cases** to generate. Cases that already have low-level tests are marked **✓ LL** so you can skip them.
4. *(Optional)* Tune the **Prompt** and **Rules**.
5. Click **Generate Low-Level Tests**. The console shows what the AI looks up for each case, and the tokens (and Copilot credits) it used. The result is `<Model>_LowLevel.md` in the **Test Case Design** folder next to your project.

Each case takes several requests, so a run takes longer than a single question. The file is saved after every case: if one fails, or you press **Cancel**, the finished ones are kept. Generating a case again replaces only that case; the others in the file stay.

When the code doesn't have something a test case asks for, the design says **Not found in the source** at that step. Review every design before you use it.

The **Rules** pin down conventions (HiL environment, debugger step paradigms, output format); the **Prompt** sets the task. Both come pre-filled with sensible defaults and can be reset.

---

[← Collaboration & Safety](06-collaboration-and-safety.md) · [Guide home](README.md) · [Next: AI Chat →](08-advanced-ai-chat.md)
