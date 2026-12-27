# 9. Code Map

[← AI Chat](08-advanced-ai-chat.md) · **Code Map** · [Next: Change Log →](10-change-log.md)

---

![Code Map](../../Media/images/code_map.png)

The **Code Map** is a visual explorer of your firmware's call graph plus a read-only IDE, joining what the compiled ELF knows (addresses, sizes, parameters, structs, globals) to your C source (which file defines each function, the call relationships, the body).

> 💡 **Preferences → Tutorials → Code Map & call graph** is an interactive tour.

## Where the data comes from

The map is built by joining two sources **by function name**:

- the **ELF / DWARF** facts from the loaded binary (verified addresses, sizes, parameter and return types, struct layouts, global types), and
- the **C source index** (which `.c` file defines each function, the caller/callee graph, and the body for the viewer).

The call-graph *edges* come from the source (DWARF has no call edges); the ELF side annotates each node with verified low-level facts. C++ names are demangled before matching. When a binary carries no call tree (stripped or relocatable objects often don't), the map falls back to the **source-derived** call graph automatically.

When the release has [several symbol files](04-releases-and-baselines.md#several-symbol-files-per-release-fbl-app-) (for example FBL and APP), the map uses all of them: every component's functions are in the graph, the call-tree check is made per component, and a function's details show which component it belongs to. A name defined in more than one component is one node, with the address of the first component and the calls of all of them.

## Verifying the call graph with object files

Source-derived edges come from reading the C text, so they can include calls the compiler never built (inside a disabled `#ifdef`, for example), and miss calls a macro makes. The Code Map can check them against what the compiler really produced, from two places:

- **The linked image (RH850 only).** When the map is built, the calls are read from the instructions of the release's ELF. Nothing extra to import. If the file is gone or was built again since, the calls from the last Code Map are kept.
- **The object files (`.o`)** of the release's build, for every processor. Click the **Objects** badge in the sidebar and choose the build-output folder. All `.o` and `.obj` files below it are scanned, and each is read once. The links appear at once, without building the map again.

The graph then shows two kinds of edges:

- **Solid (verified)**: the compiler emitted this call. Taking a function's address, for example to register a callback, is not a call. A relocation or instruction names the target, or the debug info records the callee as inlined into the caller.
- **Dashed (source-only)**: seen in the source but not confirmed. Often an `#ifdef` that is disabled in this build. Outside RH850 it can also be a call within one file that needed no relocation, so a dashed edge is a prompt to look, not proof that the call is missing.

A confirmed call that the source doesn't show, such as one made by a macro or in generated code, is added to the map.

**When links are missing**, click the **Objects** badge to open the **import report**. It lists the processor and compiler, the code sections found, how many calls were read and how many fit the Code Map, and says what looks wrong. **Copy report** puts it on the clipboard, to send to someone who can help. It holds file, section and function names, but no code.

Works with any section names (`#pragma ghs section`, AUTOSAR MemMap) and with toolchains that put a `_` before every symbol, such as Green Hills and Renesas CC-RH. Objects built with **link-time optimization (LTO)** contain compiler intermediate code rather than machine code; they are listed as failed, and the rest still import.

The object files are an addition to the release, never a replacement for its ELF: addresses and sizes still come from the linked binary.

## Building / refreshing it

A Code Map is produced when you build the mind map in [AI Generation](07-ai-test-generation.md) with source imported for the release — it re-indexes the source and rebuilds the map **offline, with no AI tokens**. If no map exists yet for the release, the view points you to generate one.

A Code Map belongs to the **release**, not to an architecture model: build it once, and every model of that release shows the same map (and its call-tree Test columns use it). Projects from earlier versions, where a map was stored with the model that was active when it was built, keep working: the most recently built of those maps becomes the release's map.

## Using the view

- **Sidebar** — status badges for whether **Source**, a **Mind Map** and **Objects** (`.o` files) are loaded, a function **search**, and the function list. Click a function to **focus** it.
- **Call graph (centre)** — the focused function sits in the middle; **Callers** are on the left, **Callees** on the right, colour-coded. Click any node to **re-center** on it and walk the tree node by node.
- **IDE panel** — the focused function's source, read-only and syntax-highlighted. Hover a symbol for its signature or `#define` value; **Ctrl-click** (Cmd-click on macOS) a symbol to focus it. A details card summarizes its callers and callees.

Source is read through the same sandboxed reader as the AI tools, so the viewer can only read files under the project's source root.

---

[← AI Chat](08-advanced-ai-chat.md) · [Guide home](README.md) · [Next: Change Log →](10-change-log.md)
