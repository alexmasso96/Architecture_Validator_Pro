import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { api } from "./api/client";
import type { JobPayload, ProjectStatus, SyncOverview, SyncStatus } from "./api/types";
import { useSSE } from "./api/useSSE";
import { nativeSetTitle } from "./native";
import { fetchLastUpdateResult, useUpdateCheck } from "./update";
import { ChangelogModal } from "./components/ChangelogModal";
import { JobProgressOverlay } from "./components/JobProgressOverlay";
import { Preferences } from "./components/Preferences";
import { StartScreen } from "./components/StartScreen";
import { Titlebar, type Tab } from "./components/Titlebar";
import { uiLog } from "./uiLog";
import { AIChat } from "./views/AIChat";
import { AIGeneration } from "./views/AIGeneration";
import { ChangeLog } from "./views/ChangeLog";
import { CodeMap } from "./views/CodeMap";
import { SyncPanel } from "./components/SyncPanel";
import { TestBuilds } from "./views/TestBuilds";
import { TargetTests } from "./views/TargetTests";
import { TestCodeInjection } from "./views/TestCodeInjection";
import { TestDesign } from "./views/TestDesign";
import { Workspace } from "./views/Workspace";

// A tab's view. It stays mounted while hidden: hidden views keep their state
// and scroll position, take no clicks or keyboard focus, and aren't painted.
function ViewSlot({
  active,
  nested = false,
  children,
}: {
  active: boolean;
  nested?: boolean;
  children: ReactNode;
}) {
  return (
    <div
      className={"view-slot" + (nested ? " nested" : "") + (active ? "" : " view-hidden")}
      aria-hidden={active ? undefined : true}
      // React 18 doesn't know `inert`; it passes it through as an attribute.
      {...(active ? {} : { inert: "" })}
    >
      {children}
    </div>
  );
}

// Groups the views that show the active release, so they start afresh when
// another release is opened.
function ReleaseViews({ children }: { children: ReactNode }) {
  return <>{children}</>;
}

// Jobs that last all night or show their progress in a place of their own.
const OWN_PROGRESS = new Set(["test_build_run", "target_test_debug", "ai_queue"]);

function basename(path: string | null): string {
  if (!path) return "Untitled";
  const parts = path.split(/[\\/]/);
  return parts[parts.length - 1].replace(/\.arch$/i, "");
}

export default function App() {
  const [status, setStatus] = useState<ProjectStatus | null>(null);
  const [activeTab, setActiveTab] = useState<Tab>("Workspace");
  // Pending Code Map focus, set when the user picks "Show in Code Map" from the
  // Workspace; consumed by the CodeMap view once it mounts.
  const [codeMapFocus, setCodeMapFocus] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [prefsOpen, setPrefsOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [importProfileOpen, setImportProfileOpen] = useState(false);
  const [columnsOpen, setColumnsOpen] = useState(false);
  const [viewBannerDismissed, setViewBannerDismissed] = useState(false);
  const [changelogOpen, setChangelogOpen] = useState(false);
  const { update, check: checkUpdates } = useUpdateCheck();
  const [toastMsg, setToastMsg] = useState<string | null>(null);
  const toastTimer = useRef<number | null>(null);
  const [activeJobs, setActiveJobs] = useState<Record<string, JobPayload>>({});
  const jobTimers = useRef<Record<string, number>>({});

  // Editing is allowed only with the exclusive lock still held. Computed with
  // optional chaining so the keyboard handler (mounted before the open/closed
  // branch) can read it via a ref without tripping the rules-of-hooks order.
  const canEdit = !!(status?.can_edit && !status?.lock_lost);

  const reloadStatus = useCallback(async () => {
    try {
      setStatus(await api.get<ProjectStatus>("/project/status"));
    } catch {
      /* worker not ready yet */
    }
  }, []);

  useEffect(() => {
    reloadStatus();
  }, [reloadStatus]);

  const [injectionPage, setInjectionPage] = useState<"hooks" | "builds">("hooks");

  // The tabs opened so far in this project: they stay mounted (see ViewSlot).
  // Kept in refs and filled while rendering, so a tab shows on its first click.
  const visitedFor = useRef<string | null>(null);
  const visitedRef = useRef<Set<Tab>>(new Set());
  const visitedInjectionRef = useRef<Set<"hooks" | "builds">>(new Set());
  const projectKey = status?.open ? status.path ?? "" : null;
  if (visitedFor.current !== projectKey) {
    visitedFor.current = projectKey;
    visitedRef.current = new Set();
    visitedInjectionRef.current = new Set();
  }
  visitedRef.current.add(activeTab);
  if (activeTab === "Test Injection") visitedInjectionRef.current.add(injectionPage);
  const visited = visitedRef.current;
  const visitedInjection = visitedInjectionRef.current;
  const [sync, setSync] = useState<SyncStatus | null>(null);
  const [syncOpen, setSyncOpen] = useState(false);

  // Long sync steps look the same as any other job, wherever they're running.
  const syncJobs: JobPayload[] =
    sync?.state === "copying" || sync?.state === "pushing"
      ? [
          {
            job_id: "sync",
            kind: "sync",
            status: "running",
            progress: sync.percent ?? null,
            message:
              (sync.message ?? "Syncing") +
              (sync.percent != null ? `… ${sync.percent}%` : "…"),
          },
        ]
      : [];

  useEffect(() => {
    if (!status?.tracked) {
      setSync((current) => (current?.state === "copying" ? current : null));
      return;
    }
    api
      .get<SyncOverview>("/sync/status")
      .then((o) => setSync(o.current))
      .catch(() => setSync(null));
  }, [status?.tracked, status?.path]);

  const toast = useCallback((msg: string) => {
    uiLog("message", msg);
    setToastMsg(msg);
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    // Longer messages (warnings) stay up long enough to be read.
    const ms = Math.min(12000, Math.max(2600, msg.length * 60));
    toastTimer.current = window.setTimeout(() => setToastMsg(null), ms);
  }, []);

  // Once, after an in-app update: say how it went (desktop/updater.py).
  useEffect(() => {
    fetchLastUpdateResult().then((r) => {
      if (!r) return;
      const to = r.to?.label || (r.to?.version ? `v${r.to.version}` : "the new version");
      toast(r.ok ? `Updated to ${to}` : `The update didn't install: ${r.error}`);
    });
  }, [toast]);

  // Lock / takeover events flip the project to view-only — refresh status so the
  // banner + edit guards update without a manual reload.
  useSSE(
    useCallback(
      (e) => {
        if (e.event === "sync") {
          setSync(e.data as SyncStatus);
          reloadStatus();
        } else if (e.event === "db-changed") {
          // The views of the active release follow status.active_release_id,
          // whichever tab opened the other release.
          const reason = String(e.data?.reason ?? "");
          if (reason.startsWith("release-") || reason === "sync-pull" || reason === "open") {
            reloadStatus();
          }
        } else if (e.event === "lock" || e.event === "lock_lost") {
          reloadStatus();
          if (e.event === "lock_lost" || e.data?.lock_lost) {
            toast("Edit lock lost — switched to view-only");
          }
        } else if (e.event === "job") {
          const job = e.data as unknown as JobPayload;
          if (!job.job_id) return;
          if (job.kind === "share_project") {
            if (job.status === "done") {
              reloadStatus();
              toast("The project is now shared.");
            } else if (job.status === "failed") {
              toast(`The project wasn't shared: ${job.error}`);
            }
          }
          setActiveJobs((prev) => ({ ...prev, [job.job_id]: job }));
          // Keep terminal jobs on screen briefly so the user sees the final
          // state, then drop them. Replace any pending timer (a late update may
          // arrive after the first terminal event).
          if (
            job.status === "done" ||
            job.status === "failed" ||
            job.status === "cancelled"
          ) {
            if (jobTimers.current[job.job_id]) {
              window.clearTimeout(jobTimers.current[job.job_id]);
            }
            jobTimers.current[job.job_id] = window.setTimeout(() => {
              delete jobTimers.current[job.job_id];
              setActiveJobs((prev) => {
                const next = { ...prev };
                delete next[job.job_id];
                return next;
              });
            }, 3000);
          }
        }
      },
      [reloadStatus, toast],
    ),
    // Also on the start screen: opening a shared project can take a while.
    true,
  );

  // Clear any outstanding job-removal timers on unmount.
  useEffect(() => {
    const timers = jobTimers.current;
    return () => {
      Object.values(timers).forEach((t) => window.clearTimeout(t));
    };
  }, []);

  // Window title: project + release + edit/view mode (drives the native window
  // title in the desktop shell; just the tab title in a browser).
  useEffect(() => {
    const base = "Architecture Validator";
    let title = base;
    if (status?.open) {
      const name = basename(status.path);
      const rel = status.active_release ? ` — ${status.active_release}` : "";
      const modeLabel = canEdit ? "Editing" : "View-Only";
      title = `${name}${rel} — ${modeLabel} — ${base}`;
    }
    document.title = title;
    nativeSetTitle(title);
  }, [status?.open, status?.path, status?.active_release, canEdit]);

  // Global keyboard shortcuts. Mounted once; reads the latest save()/canEdit via
  // refs so it never re-subscribes. ⌘/Ctrl+S saves, ⌘/Ctrl+F focuses the search
  // box (via a custom event Workspace listens for), Escape closes App-owned
  // modals (the others manage their own Escape with rename-aware nuance).
  const saveRef = useRef<() => void>(() => {});
  const canEditRef = useRef(canEdit);
  canEditRef.current = canEdit;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const mod = e.metaKey || e.ctrlKey;
      if (mod && (e.key === "s" || e.key === "S")) {
        e.preventDefault();
        if (canEditRef.current) saveRef.current();
      } else if (mod && (e.key === "f" || e.key === "F")) {
        e.preventDefault();
        window.dispatchEvent(new CustomEvent("focus-search-input"));
      } else if (e.key === "Escape") {
        setPrefsOpen(false);
        setImportOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  async function save() {
    setSaving(true);
    try {
      await api.post("/project/save");
      toast("Saved");
      reloadStatus();
    } catch (e) {
      toast(`Save failed: ${(e as Error).message}`);
    } finally {
      setSaving(false);
    }
  }
  saveRef.current = save;

  async function closeProject() {
    try {
      await api.post("/project/close");
      setPrefsOpen(false);
      reloadStatus();
      toast("Project closed");
    } catch (e) {
      toast(`Close failed: ${(e as Error).message}`);
    }
  }

  const showChangelog = () => setChangelogOpen(true);
  const changelogModal =
    changelogOpen && (update.body || update.status === "update-available") ? (
      <ChangelogModal
        version={update.label}
        body={update.body || "This version has no change log."}
        update={update}
        onClose={() => setChangelogOpen(false)}
      />
    ) : null;

  if (!status || !status.open) {
    return (
      <div className="app">
        <StartScreen
          onOpened={setStatus}
          onOpenPrefs={() => setPrefsOpen(true)}
          update={update}
          onShowChangelog={showChangelog}
          onNotice={toast}
        />
        <JobProgressOverlay jobs={syncJobs} onCancel={() => undefined} />
        {prefsOpen && (
          <Preferences
            onClose={() => setPrefsOpen(false)}
            update={update}
            onRecheck={checkUpdates}
            onShowChangelog={showChangelog}
          />
        )}
        {changelogModal}
      </div>
    );
  }

  return (
    <div className="app">
      <Titlebar
        projectName={basename(status.path)}
        release={status.active_release}
        activeTab={activeTab}
        onTab={setActiveTab}
        onSave={save}
        canSave={canEdit}
        saving={saving}
        // These dialogs belong to the Workspace, so it's shown with them.
        onImport={() => {
          setImportOpen(true);
          setActiveTab("Workspace");
        }}
        onImportProfile={() => {
          setImportProfileOpen(true);
          setActiveTab("Workspace");
        }}
        onColumns={() => {
          setColumnsOpen(true);
          setActiveTab("Workspace");
        }}
        onPrefs={() => setPrefsOpen(true)}
        toast={toast}
      />

      {status.lock_lost && (
        <div className="banner err">
          ⚠{" "}
          {String(
            status.lock_info?.message ?? "The edit lock was taken by another user.",
          )}{" "}
          You are now in view-only mode.
        </div>
      )}
      {!status.lock_lost && status.mode === "view" && !viewBannerDismissed && (
        <div className="banner warn">
          👁 View-only mode — editing is disabled.
          <div className="spacer" />
          <button
            className="banner-close"
            title="Dismiss"
            onClick={() => setViewBannerDismissed(true)}
          >
            ✕
          </button>
        </div>
      )}

      {/* Every tab stays mounted once opened and is only hidden when you
          leave it, so a build, a chat answer, the Code Map or a call tree keep
          going and keep their state. They are remounted (fresh) only when
          another project or another release is opened. */}
      <div className="views" key={status.path ?? ""}>
        {visited.has("Workspace") && (
          <ViewSlot active={activeTab === "Workspace"}>
            <Workspace
              status={status}
              active={activeTab === "Workspace"}
              sync={sync}
              onSync={() => setSyncOpen(true)}
              onReloadStatus={reloadStatus}
              toast={toast}
              importOpen={importOpen}
              importProfileOpen={importProfileOpen}
              onCloseImport={() => setImportOpen(false)}
              onCloseImportProfile={() => setImportProfileOpen(false)}
              columnsOpen={columnsOpen}
              onCloseColumns={() => setColumnsOpen(false)}
              onShowInCodeMap={(fn) => {
                setCodeMapFocus(fn);
                setActiveTab("Code Map");
              }}
            />
          </ViewSlot>
        )}
        <ReleaseViews key={`release-${status.active_release_id ?? status.active_release ?? ""}`}>
          {visited.has("Test Design") && (
            <ViewSlot active={activeTab === "Test Design"}>
              <TestDesign toast={toast} />
            </ViewSlot>
          )}
          {visited.has("AI Generation") && (
            <ViewSlot active={activeTab === "AI Generation"}>
              <AIGeneration toast={toast} />
            </ViewSlot>
          )}
          {visited.has("AI Chat") && (
            <ViewSlot active={activeTab === "AI Chat"}>
              <AIChat toast={toast} />
            </ViewSlot>
          )}
          {visited.has("Code Map") && (
            <ViewSlot active={activeTab === "Code Map"}>
              <CodeMap
                toast={toast}
                focusTarget={codeMapFocus}
                onFocusConsumed={() => setCodeMapFocus(null)}
              />
            </ViewSlot>
          )}
          {visited.has("Test Injection") && (
            <ViewSlot active={activeTab === "Test Injection"}>
              <div className="tb-host">
                <div className="tb-switch">
                  <div className="tci-modeswitch">
                    <button
                      className={injectionPage === "hooks" ? "active" : ""}
                      onClick={() => setInjectionPage("hooks")}
                    >
                      Test Code
                    </button>
                    <button
                      className={injectionPage === "builds" ? "active" : ""}
                      onClick={() => setInjectionPage("builds")}
                    >
                      Test Builds
                    </button>
                  </div>
                </div>
                {/* Both pages stay mounted too: a build started from Test Code
                    keeps its console when you look at Test Builds. */}
                {visitedInjection.has("hooks") && (
                  <ViewSlot active={injectionPage === "hooks"} nested>
                    <TestCodeInjection toast={toast} canEdit={canEdit} />
                  </ViewSlot>
                )}
                {visitedInjection.has("builds") && (
                  <ViewSlot active={injectionPage === "builds"} nested>
                    <TestBuilds toast={toast} canEdit={canEdit} />
                  </ViewSlot>
                )}
              </div>
            </ViewSlot>
          )}
          {visited.has("Target Tests") && (
            <ViewSlot active={activeTab === "Target Tests"}>
              <TargetTests toast={toast} canEdit={canEdit} />
            </ViewSlot>
          )}
          {visited.has("Change Log") && (
            <ViewSlot active={activeTab === "Change Log"}>
              <ChangeLog toast={toast} canEdit={canEdit} />
            </ViewSlot>
          )}
        </ReleaseViews>
      </div>

      {sync?.state === "pulling" && (
        <div className="modal-overlay">
          <div className="modal confirm-modal">
            <div className="confirm-body">{sync.message}</div>
          </div>
        </div>
      )}
      {syncOpen && (
        <SyncPanel
          status={status}
          toast={toast}
          onClose={() => setSyncOpen(false)}
          onChanged={reloadStatus}
        />
      )}

      <JobProgressOverlay
        jobs={[
          ...Object.values(activeJobs).filter((j) => !OWN_PROGRESS.has(j.kind)),
          ...syncJobs,
        ]}
        onCancel={(id) => {
          api
            .post(`/jobs/${id}/cancel`)
            .catch((e) => toast(`Cancel failed: ${(e as Error).message}`));
        }}
      />

      {toastMsg && <div className="v-toast">{toastMsg}</div>}
      {prefsOpen && (
        <Preferences
          onClose={() => setPrefsOpen(false)}
          onCloseProject={closeProject}
          update={update}
          onRecheck={checkUpdates}
          onShowChangelog={showChangelog}
        />
      )}
      {changelogModal}
    </div>
  );
}
