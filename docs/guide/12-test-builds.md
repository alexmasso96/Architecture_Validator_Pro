# 12. Test Builds

[← Test Injection](11-test-injection.md) · **Test Builds** · [Next: Shared Projects & Sync →](13-shared-projects-and-sync.md)

---

![Test Builds](../../Media/images/test_builds.png)

**Test Builds** prepares named builds for testing on a real ECU, such as `Watchdog build`, builds them one after another overnight, and swaps them into the folder your debugger points at. You keep one mapped folder instead of several copies of a release.

Open it with **Test Builds** at the top of the **Test Injection** view.

> 💡 **Preferences → Tutorials → Test Builds** walks through it on a simulated screen.

## What a test build is

A test build is a [test project](11-test-injection.md) attached to one release. Test builds aren't compared with Main or analysed. They can hold code that a normal pipeline would fail, such as a `while(1)` for a watchdog test or an MPU violation, so a build is judged only on whether its build command succeeded. They never change the release's symbols, Code Map, call graph or test results.

**Main** is the release's clean build, with no test code. It's what you switch back to.

## Set up a build

1. Set the project's paths once in **Preferences → Paths**: source folder, build folder, build output folder, terminal, build command and clean command. On a mapped drive, choose the folders on that drive. The clean command matters: without it, objects from the previous build can end up in the next one.
2. Select the release in the table. Builds always belong to one release, so R2 needs its own builds even if it uses the same test project.
3. Under **Builds for the selected release**, enter a name, check the test project, and click **Add build**. If the button stays disabled, hold the pointer over it to see what's missing.
4. A build uses the project's settings, and follows them when they change. Click **Edit** and fill a field only where this build differs, such as its own build command. A field you fill is marked **this build only** and is saved as you type. **Use project** empties it again. Each run shows in its console which command it runs, and in which folder.
5. Under **Tracked files**, choose what to keep: files or folders, with a role of **Flash**, **Symbols**, **Source** or **Objects**. Folders accept patterns such as `**/*.hex`. Files in the build output folder are kept relative to it, files in the source folder are kept as **Source**, and other files are kept by their full path. Only the tracked files are saved from a build, so the build output folder is optional: it's needed only for tracked files kept relative to it, and it lets the same list work on another PC where the folder sits elsewhere. The project-wide list applies unless a build has its own, and the list menu shows how many entries each list holds. If you don't track any Source files, the files your hooks change and your test files are kept.

The **Build** button under **Test Code** is a quick check: it runs the build command in the build folder without applying hooks and without keeping anything. If it can't start, the reason is shown in the build console.

Track your `.o` files with the **Objects** role. They're kept for Main only, so you can import them later from clean output.

## Clean release data first

Architecture testing needs the release's clean source and `.o` files, so they should be imported before injected code exists. If either is missing, a run or **Export** tells you which one and offers **Continue anyway**, which is recorded under your name. You might choose this because the release hasn't been built yet. Importing later is never blocked: use **Import from Main capture** so that no test code gets in. A release with no source can still build Main, but builds with hooks are skipped.

## Run overnight

Tick the builds and click **Check and run…**. The app lists anything that would fail, and you can drop those builds and start the rest. The run then:

- builds **Main** first, only if you ticked it. Main takes as long as any build and your test builds don't need it: tick it when you want a clean build to switch back to, or use **Capture from folder…** for one you already built. The check before the run reminds you when the release has no complete Main capture. A failed Main doesn't stop the test builds
- for each build, applies its hooks, runs the clean and build commands, saves the log and captures the tracked files
- puts your source folder back after each build, so one build's hooks can't reach the next
- carries on if a build fails, and marks a build **Incomplete** if a tracked file is missing

The run holds the edit lock and keeps the machine awake, with the app minimized and the screen locked or off, so a run of several long builds can go on overnight. It can't stop a sleep you ask for, such as **Start → Sleep** or closing a laptop's lid. While the window is minimized the console may skip lines; each build's whole log is saved under **Log**. If the app or machine stops, the next start offers **Resume**, which restores the source folder and continues from the first unfinished build. On a [shared project](13-shared-projects-and-sync.md), a finished run publishes by itself.

## Switch the mapped release

Under **Mapped release**, choose the folder your debugger points at. It's saved for you on this PC, because paths differ between PCs. Pick a build and click **Switch**, and the app tells you when it's finished. Then flash from your debugger as usual.

- Only files that differ are transferred, and files the app didn't place there are left alone.
- If a file was changed outside the app, such as by a manual rebuild, you're asked before it's overwritten.
- If the debugger has a file open, the app names it. Close the debugger and switch again.
- If the NAS drops during the download, the mapped folder doesn't change.
- If a switch is interrupted while files are being replaced, the next start offers to finish it or go back.

Switching back to **Main** is the same action, and it doesn't need the edit lock. If you change the release in the table, that release's builds are listed instead, and the mapped folder stays as it is. The app warns you if it holds a build from another release.

## Where binaries are kept

Binaries are stored next to the project in `Project.arch.binaries/`, not inside it and not on each PC. Each file is stored once, so a file that's the same in Main and in a test build takes no extra space. **To copy a project elsewhere, copy this folder too.** Deleting a build keeps its files until you click **Clean up** under **Binary store**.

---

[← Test Injection](11-test-injection.md) · [Guide home](README.md) · [Next: Shared Projects & Sync →](13-shared-projects-and-sync.md)
