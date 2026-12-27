# v3.5.0-beta.3 — Tabs keep their work, the AI finds its way

This beta fixes problems found while using beta.2, and reworks how the AI looks things up in AI Chat, Target Tests and AI Generation.

> ⚠ **This version changes the project format.** Don't use older versions on a project that this one has opened for editing. They can't open it any more and only say "Internal Server Error". An older version that tries it on a shared project can also keep it locked for about 10 minutes. **Update the app on every PC first,** and keep a copy of important projects.

## 🗃️ Releases: every model keeps its own ports
- **Fixed: switching releases could hide ports, or put one model's ports into another.** A release had only one list of ports, of whichever model was open. Now it keeps the ports of every model, and switching releases switches all of them.
- **Baselines hold every model.** Before, they held only the model that was open. **Compare** and the baseline view say so when an older baseline doesn't have the model.
- **A branch starts with its own release's ports,** also when another release is open.
- **Your existing projects are converted when you open them for editing.** Each old list goes to the model it clearly fits. **Manage Releases** shows what was chosen, so you can correct it, and asks you when it isn't clear. Nothing is deleted, and opening a project to view it changes nothing.
- **Ports that belong to no release are kept.** After you delete the open release, the table still shows ports. If you change them and then open another release, they're saved as a release named **Kept ports**.
- **Renaming a column** now renames it in every release and baseline. A deleted column stays in baselines.
- **While a baseline is open, imports and copied models are refused.** They would have been lost when you left it.
- **Fixed: a copied model could have old ports, or none.**
- **Shared projects:** the app asks before it converts one, because everyone who works with it needs this version afterwards. A Sync Worker of an older version is replaced first.
- **Fixed: a push that stopped at the very end could look like a conflict** and leave a conflict copy. While a project with a conflict stayed open, a new copy was saved at every check.
- **A model with ports in another release** can't be deleted for good by mistake.

## 📓 A log of the whole app (new)
- **Set a log folder in Preferences → Paths,** and the app writes down what you do, what it does and how long it takes, what the project's data looks like and how well the ports match. It also logs every AI conversation, errors, and moments when the window doesn't react. Passwords and keys are left out. A folder that is slow or gone never holds up the app: it goes on writing as soon as it can.
- **The Gemini key is no longer part of the address the app calls,** where error messages could show it.

## 🤖 AI Chat and Target Tests: better lookups, no lost answers
- **The agent can find things from plain words.** Before, it had to guess keywords, and then read whole files. It can now search for a symbol by meaning ("window pinch current limit" finds `pinch_thresh_ma`), see a function's code directly, and ask who writes, reads or calls something.
- **It tells writes from reads, calls and comments,** also in code split over `#if` branches, and it isn't misled by a Code Map built from an older copy of the source.
- **It knows the architecture ports** of every model, not only the ones of the open model.
- **Fixed: searching in one file always found nothing,** so the agent concluded that the text wasn't there.
- **Fixed: asking about a variable returned some function with a similar name.**
- **Generated files no longer flood the results.** They come last, and a file is read in parts instead of whole.
- **Fixed: a long search ended with an error and no answer.** At its limit, the agent now answers from what it has found. The limit is also higher, and old results make room when the context window fills up.
- **Fixed: slow self-hosted models were cut off after 2 minutes.** Ollama now has no time limit once it writes.
- **Stop takes effect at once,** also while the model is loading or reading, and ends the generation on an Ollama server.
- **Fixed: with Claude models on Copilot, the agent could stop after "Let me look…".** Not yet tried with a real Copilot account.

## 🔌 Your company's own model from the Copilot CLI file (new)
- **Preferences → AI Settings → vLLM → Import Copilot CLI file…** takes the address, the tool calling and the effort levels from the .json file that Copilot CLI uses for your own model servers. Keys in the file aren't imported.
- **vLLM models can have an effort level** in AI Chat, when the imported file lists them. **Max output** now works for vLLM too.
- **Fixed: a model's thinking could end up in the answer,** or start lookups it only thought about, when the vLLM server doesn't separate the thinking itself.

## 🎯 Target Tests: breakpoints where you mean them
- **Breakpoints by function and line text:** `target.break_at("Speed_Main", text="if (a == B)")`. winIDEA finds the line in the source it debugs, so the test still fits when line numbers change. The AI uses this too.
- **Fixed: `not_reached` could pass too early** when another breakpoint of the script stopped the target first. It now runs for the whole time.
- **A line without code is reported,** with the nearest lines that have code, instead of leaving it open where the target stops.
- Not yet tried with a real winIDEA.

## 🧪 AI Generation reads the code
- **The AI now looks up the code for each test case,** with the same tools as AI Chat. Before, it was given the first 12,000 characters of the files that shared most words with the test cases, which in a project with generated RTE files was often only generated code.
- **The code mind map is now really used.** It was shown in the view, but never sent to the AI.
- **The console shows what the AI looks up,** and the tokens and credits each case used. A run takes longer than before, because each case takes several requests.
- **Fixed: generating one test case removed the others from the output file.** Only the cases you generate are replaced now.
- **Fixed: one failed test case lost the whole run.** The file is saved after every case, so finished ones are also kept when you cancel.

## 📝 Change Log: the AI summary works
- **The AI Summary panel had no way to fill it.** Choose a model and click **Write summary**: the AI reads the changes and the code around them, and writes the change log with the interfaces affected and what is worth testing.

## ☾ Overnight queue (new)
- **Let the AI work while you're away.** Add test designs, Target Tests questions and approved target tests to a queue, and start it now or at a time you choose. The answers are there in the morning, and can be saved as one Markdown file.
- **It ends when you say so:** at a time, or at a number of Copilot credits. The computer is kept awake.
- **Safe on the ECU:** from the queue, the AI never flashes, and only approved tests are run. The queue and your own chat never use the target at the same time.

## 💉 Test Injection: hooks from test code you already integrated
- **New: ⇄ next to Changed Files** takes the test code out of a copy of the project it was written into. The app compares the copy with the release's source, or with the version it was written into, and turns every addition into a hook. You see each file's changes and choose what it becomes: hooks, a whole file, or nothing.
- **Changed lines work too:** the original lines are switched off with `#if 0`, and the new ones follow. Hooks are only offered when they give exactly the same file back. If a later release changed those lines, you're told instead of the change being switched off.
- **Fixed: special characters in files that aren't UTF-8,** such as ° in a text, were damaged in test builds of a file with hooks. They stay as they are now.
- **Import again** when the test code changed. Only what the last import made is replaced.
- **Fixed: listing the functions of a file the parser can't fully read took seconds,** and minutes for a very large one, because two parsers kept handing it to each other.

## 🎯 Target Tests: logs for trying it on an ECU
- **New: logs of the target,** in the log folder. Every connection check, run, debug session and AI answer writes a text file there with everything sent to winIDEA and its replies, so a problem on your bench can be found from the files.
- **The connection check says when winIDEA's SDK is for another Python version,** and what to do. The app needs winIDEA 9.21.408 or newer, or a matching SDK in a folder of its own.
- **Fixed: a script the AI tried could change variables although memory writes were off,** when it was written in an unusual way.
- **Stop now also ends a script the AI is trying,** which has the same time limit as a test.
- **Something your winIDEA version can't do is now reported as that,** instead of as an internal error.

## 🔗 Object files: links from Green Hills and Renesas builds
- **Fixed: calls were lost when the code isn't in a section named `.text`,** as with `#pragma ghs section` or AUTOSAR MemMap. Every section that holds code is read now.
- **Fixed: files with one or two functions kept the `_` before their names** and matched nothing. The whole folder decides now, together with the release's own function names.
- **Fixed: calls within one file were missing on RH850,** because the assembler leaves no trace of them outside the code. They are read from the instructions now.
- **On RH850 the linked image confirms calls by itself,** also without object files. Build the Code Map again to see it.
- **Imported links show at once.** Before, the Code Map had to be built again. Calls that only the compiler's output shows, such as those made by macros, are added to the map.
- **New: an import report,** opened from the **Objects** badge. It says what was read, what fits the Code Map and what looks wrong.
- **Only real calls count as verified.** Taking a function's address, as when a callback is registered, isn't a call, and tables between the code aren't read as calls. Where several `static` functions share a name, only the calls all of them make are used.
- **The calls come from the release's own image.** A later build at the same place isn't mixed in.
- **Renesas `.obj` files** are found, too.
- Tested on RH850 files put together by hand, not yet on the output of a Green Hills compiler.

## 🪙 AI Chat: tokens, credits and context
- **Credits are what Copilot reports for each request,** instead of a guess from the balance, which was rounded and included use elsewhere. A guess is still shown when Copilot reports nothing, marked **≈**. Not yet tried with a real Copilot account.
- **Cached tokens are counted apart.** The agent repeats the conversation after every lookup, so one total made a short question look enormous.
- **The context meter is closer to the truth.** It showed about a third less than the model counted.
- **Ollama uses the context size set on your server.** The app used to override it with 16k. A 16k saved in **AI Settings** is ignored, because it was saved there even if you never chose it: enter it again if you want it.
- **Target Tests shows tokens, credits and context too.** Its AI uses the same code tools as AI Chat.
- **Claude with an API key uses prompt caching,** which makes long searches cheaper.

## 🗂️ Tabs keep their state
- **Fixed: switching tabs reset the tab you left.** Each tab now stays open in the background once you've opened it. A build keeps running and its console keeps filling, the call tree and the Code Map stay where you left them, and an AI Chat answer keeps coming while you look at another tab.
- **Fixed: after switching tabs a few times, the app could stop showing the code or the objects** until it was restarted. Every tab opened its own live connection to the app and reloaded everything each time it was shown, which could leave the app waiting. All tabs now share one connection, and nothing is reloaded just because you switched tabs.
- **The tabs start afresh when you open another release or project,** so they never show the previous release's data.
- **Import, Profile and Columns** now switch to the Workspace, where their dialogs open.

## 🏗️ Test Builds: long runs
- **Main is built only when you tick it.** It used to be built in every run whose Main capture wasn't complete, such as when one tracked file was missing, which added hours to a run. Tick **Main** in the builds table to build it too, or use **Capture from folder…**. The check before a run reminds you when there's no clean build to switch back to.
- **A failed Main no longer skips the release's test builds.**
- **Fixed: a build's own command seemed to be ignored.** A build's settings are now saved as you type. Before, they were only kept after **Save settings**, so a command typed into a build was lost when you left without pressing it, and the run used the project's command. The run console now shows each command it runs, and in which folder.
- **Fixed: a long run could stall with the screen locked.** On Windows the app now also asks to keep running while the screen is locked or off, which laptops with Modern Standby need, so a run of several 2-hour builds can go on overnight. It can't prevent a sleep you ask for, such as closing the lid.
- **The consoles stay responsive after the window was minimized.** Output is added a few times a second instead of line by line, and a window that wasn't reading skips lines instead of building up hours of them. Each build's whole log is still saved. Test Code's console no longer shows the output of Test Builds runs.

## 🐞 Fixed
- **Fixed: an empty command window opened on Windows when building.** Builds, from Test Code and from Test Builds, now run without a window, and their output still shows in the build console. **Terminal** still opens a window, because that's what it's for.
- **Fixed: a call-tree Test column's mode couldn't be changed after it was added.** In **Columns**, each Test column now offers **All calls** or **Verified calls only**. Run the test again after changing it to update its results.
- **Fixed: a test build wouldn't start without a build output folder,** even though only the tracked files are saved. The folder is now needed only for tracked files kept relative to it, and the check before a run names those files. Files tracked by their full path work without it.
- **Fixed: AI Chat stayed on "Loading the release's source…".** The file tree now shows as soon as the files are listed, without waiting for the list of functions, which takes longer on a large release. A release without source files says so instead of loading forever.

# v3.5.0-beta.2 — Test Builds use the project's paths

This beta fixes what came up when Test Builds was tried on a real release. It has been tested on macOS only, not yet on Windows with a mapped drive.

## 🏗️ Test Builds: set the paths once
- **Builds use the project's paths.** Set the source folder, build folder, build output folder, terminal, build command and clean command once in **Preferences → Paths**. Every build uses them, and follows them when they change.
- **New in Preferences → Paths:** **Build output folder** and **Clean command**.
- **A build only keeps what's different.** An empty field shows the project's value. A field you fill is marked **this build only**, and **Use project** empties it again.
- **Builds made with beta.1 follow the project's paths too.** Settings that only repeated the project's are emptied the first time you open the project for editing. Settings you changed are kept.
- **The check before a run says when the build folder can't be found,** and where each missing setting is set.

## 🐞 Fixed
- **Fixed: the in-app file browser replaced a mapped drive with the folder behind it.** A folder chosen on a mapped drive now keeps its drive letter.
- **Fixed: Add build stayed disabled.** The test project is now chosen for you, and the button says what's missing when it's disabled.
- **Fixed: tracked files seemed to disappear after visiting Test Code.** The list you were looking at stays shown, and the list menu shows how many entries each list holds. Opening a build's settings no longer switches the list.
- **Tracked files are kept relative to the right folder:** files in the build output folder relative to it, and files in the source folder as **Source**.
- **Fixed: Build in Test Code seemed to do nothing.** When a build can't start, the reason is now shown in the build console. Build runs your command without hooks; Test Builds applies them.
- **The build console no longer saves the project on every key you type,** only once you stop typing.

# v3.5.0-beta.1 — Target Tests on the ECU, in-app updates, any project file in a test build

This is a beta version. Target Tests has been run on the built-in simulator only, not yet on an ECU, and installing an update in place has not been tried on a packaged build. Install this beta by hand from the files below; later versions can be installed from inside the app.

## 🎯 Target Tests (new)
- **Architecture tests that run on the real ECU through winIDEA.** The AI drives the debugger to find out how a function is reached, and writes what worked as a short test script. You review, correct and approve it. Approved tests then run without the AI.
- **Tests are grouped into test suites, one per architecture model.** A test the AI writes goes into the suite of the model it checks. Fold a suite, tick all its tests, run it, or add a test to it. Move a test with the box next to its title.
- **Stop when a variable is read or written** (`break_on_write`, `break_on_read`), to test a variable port: run, then check who accessed it.
- **More to read on the target:** a caller's arguments (`read(expr, frame=1)`), a symbol's address, size and type, core registers and memory.
- **Call a function on the target** from a test (`call`). It needs **Allow memory writes**, like a write does.
- **The AI can check that the ECU runs the program winIDEA is set up to download,** and can flash it when you ask. Flashing needs the new **Allow flashing** switch, which is off by default.
- **Try it without an ECU:** choose **Simulator** in the connection settings.

## ⤓ In-app updates (new)
- **Download and install an update from inside the app,** on Windows and macOS. The download is checked against GitHub's SHA-256 checksum, and the app restarts into the new version. If the new version doesn't start, the old one is put back.
- **Beta versions:** in **Preferences → Updates**, choose **Beta versions** to see the list of betas. Pick one, read what's new in it, and download it. You can go back to an older version; a project saved with a newer version may not open in it.
- **Releases** stays the default and never offers a beta.

## 🧪 Test Injection: change any file of the project
- **The whole project folder is listed,** not only the C sources: makefiles, ARXML files, linker scripts. Folders are read when you unfold them.
- **Change any text file for a test project** with **✎ Change file**, for example to build without compiler optimizations. The test project keeps its own copy and the original isn't touched. A test build writes the copy over the original, builds, and puts the original back.
- **Changed Files** lists everything a test project changes in a build: the files it replaces, the files it adds and the files its hooks go into. **Compare** shows a copy next to its original.
- **You're told when an original has changed** since you changed its copy: in the list, in the pre-flight check and in the build result.

# v3.4.0 — AI Chat reads your code, VS Code style

## 💬 AI Chat answers from your code
- **Fixed: AI Chat answers rarely pointed at real code.** The chat now lets the AI read the release's source: it searches it, opens files and looks up functions and their callers before it answers. Each answer lists what it looked at.
- **Laid out like VS Code:** files, functions and your chats on the left, the code in the middle, the chat on the right. Drag the borders to resize.
- **Click a function or `file.c:123` in an answer** to open the code and highlight it. Code blocks are coloured and have a **Copy** button, and tables show as tables.
- **Ask about selection:** select code in the middle and send it to the chat.
- **Rebuild your Code Map and mind map once** if they were built before V3.3.0, so the AI gets the new structure.

## 🤖 Models, effort and context
- **One model list for all your AI accounts.** The chat remembers the last model and its settings, and the last model of each account.
- **Pick the reasoning effort** for models that support it, and the **context size**: for Ollama, the window the model runs with; for other accounts, how much of the window the chat may fill. When a long chat no longer fits, the oldest messages are left out, and the answer says so.
- **A ring next to Send shows how full the context is.** Hover over it to see what fills it.

## 💳 Credits
- **See your GitHub Copilot credits** left this month and when they reset.
- **Each chat shows what it used:** Copilot credits, tokens in and out, and the number of requests. Each answer shows its own tokens.

## 🗂️ Chat history
- **Every chat is saved,** per project and per user, encrypted on your computer. It isn't stored in the `.arch` file, so it also works in read-only projects. Open, rename or delete chats under **Chats**.
- **Edit a prompt and send it again**, optionally with another model, **roll back** the chat to a prompt, or **retry** an answer with the same or another model.

## 🧑‍💻 Agents and rules
- **Pick an agent for the chat:** *Ask*, *Test Engineer* or *Code Reviewer*, or create your own with its instructions, its tools and a preferred model.
- **Rules** are added to every request, or only when the file open in the chat matches, for example `**/*.c`. You can now also edit the project's chat rules here.
- **Agents and rules are saved in the project,** so everyone on it shares them. They use the same files as VS Code's Copilot: import them from a checkout's `.github` folder, or export them there.

## 🔐 AI accounts
- **Fixed: the saved AI keys could be lost** when the app couldn't read its credentials file. That file is now kept aside, not overwritten.

# v3.3.2 — Newer Copilot models work in chat

## 🤖 AI models
- **Fixed: some newer Copilot models failed with "HTTP 400 … not accessible via the /chat/completions endpoint".** Models such as `gpt-6-luna` only work through a newer Copilot API, and the app now uses it for them. Other models work as before.

# v3.3.1 — Your full list of AI models

## 🤖 AI models
- **Fixed: the model picker only showed an old, built-in list** for GitHub Copilot, OpenAI, Anthropic and Gemini. It now shows the models your account actually has, including the newest ones.
- **Copilot shows the same models as VS Code:** chat models your account or company allows. Models you still need to turn on in your Copilot settings are listed too.
- **The list is checked again every 10 minutes,** and right away when you sign in, change your API key or change the GitHub host. If a provider can't be reached, the built-in list is shown instead.

# v3.3.0 — Better AI mind maps, a sharper Code Map, GitHub Enterprise sign-in, a separate Sync Worker

## 🧠 AI mind maps built from your Code Map
- **The mind map now comes from the Code Map and your ports' matched functions,** not from guessing by keyword. It lists each port with its function, parameters, return type and line, what runs it, the data it uses and the most important functions around it.
- **One map per model, plus one for the whole project.** In AI Chat, pick **Mind Map: This model** or **Whole project**. The project map shows what runs each model and the calls and data shared between models. Small and self-hosted models answer better with less to read.
- **Rebuild the mind map once to get the new format.** Older maps still work until then.

## 🗺️ The Code Map reads your source better
- **Source files are now read with tree-sitter,** a real C parser. The old scan stays as the fallback for C++ files and for files it can't parse.
- **Functions that return `const` pointers are found.** The old scan missed them, for example every `*_GetState` function in the test project.
- **AUTOSAR-style macros such as `FUNC`, `P2VAR`, `P2CONST` and `STATIC` are understood,** including the macros your project defines itself.
- **Calls are listed in the order the code makes them,** not alphabetically.
- **Test-column results don't change:** reads, writes and conditions are worked out the same way as before.

## 🔐 Copilot through GitHub Enterprise
- **Sign in to Copilot with a GitHub Enterprise Cloud account (GHE.com).** Enter your company's GitHub host for Copilot under **Preferences → AI Settings**, then sign in as usual.
- **GitHub Enterprise Server isn't supported,** because it doesn't offer Copilot. The app now tells you so instead of failing quietly.

## 🔄 Sync Worker
- **The Sync Worker is now its own small program,** shown as **Architecture Validator Pro Sync** in Task Manager, next to the app. It starts faster and uses less memory.
- **It has its own icon,** with a sync badge, and the app has a new icon too.
- **Sync now shows that it's checking,** with the tray icon turning for a few seconds, and then tells you when nothing changed.
- **Fixed: a shared project could stay locked** when opening an encrypted one was stopped, for example at the master password prompt. Others couldn't open it until the lock timed out.
- **Lock messages show the time in your time zone,** not UTC.

## ⚠️ Known issue
- **The update pill can stay yellow** when GitHub's limit on update checks is used up. Hover over it to see why. It doesn't affect the app, and it's planned for a later release.

# v3.2.2 — Test Injection fixes, search, new guides

## 🪝 Hooks land where you put them
- **Fixed: a hook could land in the wrong place and still show exact.** A line such as `{` or `}` appears all over a file, so a hook could end up after the first one. Hooks now remember 3 lines of code on each side, and blank lines, comments and indentation don't count.
- **Hooks you already have keep working.** One that can't be told apart from another place now shows **fuzzy** instead of **exact**, so check those in the preview.
- **The source view is read-only in Edit mode.** Typing there was never saved, and it could shift the place of the next hook.
- **Hook at cursor asks you to click a line first,** so a hook can't land on line 1 by accident.

## 🔍 Find your code
- **Search the source by function or file name.** Picking a function opens its file at that line.
- **Folders start closed.**

## 📁 Your own test files
- **The app asks where they go in the source tree,** shows the path each file will get, and warns you if a file would replace a source file.
- **Remove a test file** with the ✕ that appears when you hover over it.
- **A test file that replaces a hooked source file is now reported as a conflict.** Before, those hooks were lost without a word.

## 🔨 Building
- **`make 0` runs from your make script's folder.** Before, with no working directory set, it ran from the app's install folder and `make` wasn't found. Your existing make script setting keeps working.
- **Preferences → Paths is now Build folder and Build command.** You no longer have to pick a script, and you can enter a folder or a script path.
- **Settings reach the Build Console straight away,** and new test builds start from them.
- **Press Enter in the command box to build,** or click **Terminal** to open an empty terminal in the build folder.
- **Command Prompt is the default terminal on Windows** for new projects, and commands with quoted paths now work there.
- **Fixed: the Build Console slid under the source view** after collapsing and expanding it.

## 📖 Guides
- **New guide pages for Test Builds and Shared Projects & Sync,** and a rewritten Test Injection page.
- **New in-app tutorials** for Test Builds and shared projects, under **Preferences → Tutorials**, and an updated Test Injection tutorial.

## ⚠️ Known issue
- **The update pill can stay yellow** when GitHub's limit on update checks is used up. Hover over it to see why. It doesn't affect the app, and it's planned for a later release.

# v3.2.1 — Sync Worker fixes for Windows, clearer progress, update check

## 🪟 Sync Worker window
- **The window opens from the tray on Windows.** It now does the same Windows start-up as the app and has its own WebView2 profile.
- **Opening it twice brings the open window forward,** and a window that crashed can't stop the next one from opening.
- **The worker and its window keep log files,** `sync-worker.log` and `sync-window.log` in the app's `sync` data folder, so a failure can be traced.

## 🔄 Clearer progress for shared projects
- **Adding a project shows every step,** and if it fails, you see why. Before, some failures showed nothing at all.
- **Sharing the open project keeps you in it.** A progress card shows each step, the app no longer drops back to the first window, and a failed share leaves your session as it was.
- **Opening a shared project for the first time shows its progress,** including on the start screen.
- **The tray icon turns while data is moving,** and so does the sync icon in the status bar.
- **Setting up a shared project is lighter on the share,** with one write where there used to be about a hundred.

## 🔔 Update check
- **The pill can't stay on Checking.** The check uses the repository's current address, has a time limit, and tries once more if it fails.
- **If the check fails, hover over the pill to see why.**

# v3.2.0 — Test Builds, shared projects on a NAS, Sync Worker

## 🔨 New: Test Builds
- **Named builds per release**, such as `Watchdog build`, set up under Test Injection → **Test Builds**. Each has its own build and clean commands, and you choose which files, folders and patterns to keep.
- **Overnight runs.** Builds run one after another, unattended. Main is built first if the release has no clean capture, a failed build doesn't stop the rest, and your source folder is put back after every build, so hooks can't reach the next one. An interrupted run can be resumed, and the machine stays awake until the run ends.
- **Switch the mapped release.** Pick a build, and the folder your debugger points at gets it. Only files that differ are transferred, files changed outside the app are never overwritten without asking, and an interrupted switch can be finished or undone. Flash from your debugger as usual.
- **Clean-release lock.** Before code changes, the app checks that the release's clean source and `.o` files are imported. You can continue anyway, which is recorded under your name, and importing later is never blocked.
- **Binaries stay on the share**, next to the project in `Project.arch.binaries/`, with each identical file stored once. Copying a project elsewhere needs that folder too.
- Test builds are for real ECU testing only. They're never compared with Main, and they never change a release's symbols, Code Map or results.

## 🔄 New: shared projects and the Sync Worker
- **Share a project on a NAS.** You work on a local copy, and only the parts that changed travel. One user edits at a time, and everyone else can keep viewing.
- **Sync Worker.** A small tray applet that keeps shared projects current in the background, even with the app closed. Turn on **Start at login** in its menu.
- **Changes are tracked in the Sync Worker,** for example `alex → Release 2.1 → Code Map`, so they don't clutter the app or the change history.
- **Safe when things go wrong.** Work that can't be published is kept as a conflict copy and never merged. A share that drops out leaves your session open, and encrypted projects sync without the master password reaching the worker.

## 🔒 Edit lock
- **A wrong clock on another PC can no longer free a lock that's in use.**
- **A heartbeat can no longer leave a half-written lock,** which another session could have treated as free.
- **A lock left behind by a crash is free after 10 minutes of silence.** With the Sync Worker running, that needs no waiting in the app.
