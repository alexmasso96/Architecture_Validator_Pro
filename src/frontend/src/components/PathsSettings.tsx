import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import type { BuildSettings, ProjectMode,  TerminalKind } from "../api/types";
import { BUILD_SETTINGS_EVENT } from "../settings";
import { refreshUiLog } from "../uiLog";
import { FolderPicker } from "./FolderPicker";
import { TerminalIcon } from "./Icons";

// Visual terminal options for the build runner. Each carries a brand-ish tint so
// the picker reads at a glance (issue 8).
const TERMINALS: { key: TerminalKind; label: string; tint: string }[] = [
  { key: "cmd", label: "Command Prompt", tint: "#3b4252" },
  { key: "powershell", label: "PowerShell", tint: "#1f4f8b" },
  { key: "bash", label: "Bash", tint: "#43a047" },
  { key: "wsl", label: "WSL", tint: "#e95420" },
];

type BrowseTarget = "build_cwd" | "source_path" | "output_path";

const BROWSE_TITLES: Record<BrowseTarget, string> = {
  build_cwd: "Choose build folder",
  source_path: "Choose source folder",
  output_path: "Choose build output folder",
};

// Preferences → Paths. Build-tooling paths are project-scoped (stored in the
// open project's meta via /injection/settings), so this panel only works with a
// project open — it shows a notice otherwise.
export function PathsSettings() {
  const [settings, setSettings] = useState<BuildSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [browse, setBrowse] = useState<BrowseTarget | null>(null);
  useEffect(() => {
    (async () => {
      try {
        setSettings(await api.get<BuildSettings>("/injection/settings"));
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          setUnavailable("Open a project to configure build paths.");
        } else {
          setUnavailable((e as Error).message);
        }
      } finally {
        setLoading(false);
      }
    })();
  }, []);

  async function patch(p: Partial<BuildSettings>) {
    setSettings((s) => (s ? { ...s, ...p } : s));
    try {
      await api.post("/injection/settings", p);
      window.dispatchEvent(new Event(BUILD_SETTINGS_EVENT));
      setNote("Saved");
      window.setTimeout(() => setNote(null), 1400);
    } catch (e) {
      setNote(
        e instanceof ApiError && e.status === 409
          ? "Open the project for editing to change paths."
          : `Save failed: ${(e as Error).message}`,
      );
    }
  }

  function onBrowsed(path: string, _mode: ProjectMode) {
    const target = browse;
    setBrowse(null);
    if (target) patch({ [target]: path } as Partial<BuildSettings>);
  }

  if (loading) {
    return (
      <div className="prefs-body">
        <div className="center-msg">
          <span className="spin" /> Loading…
        </div>
      </div>
    );
  }
  if (!settings) {
    return (
      <div className="prefs-body">
        <div className="prefs-placeholder">{unavailable}</div>
        <LogFolder />
      </div>
    );
  }

  return (
    <div className="prefs-body">
      <PathField
        label="Source code (on disk)"
        hint="The source folder every test build uses unless it sets its own. A run writes a build's hooks here and puts the files back afterwards."
        value={settings.source_path}
        placeholder="/path/to/src"
        onChange={(v) => patch({ source_path: v })}
        onBrowse={() => setBrowse("source_path")}
      />

      <PathField
        label="Build folder"
        hint="Your make script or the folder it's in. Builds run from that folder."
        value={settings.build_cwd}
        placeholder="/path/to/make.cmd"
        onChange={(v) => patch({ build_cwd: v })}
        onBrowse={() => setBrowse("build_cwd")}
      />

      <PathField
        label="Build output folder"
        hint="Where a build leaves its .elf, .hex, .map and .o files. Test Builds keeps the tracked files from here."
        value={settings.output_path}
        placeholder="/path/to/output"
        onChange={(v) => patch({ output_path: v })}
        onBrowse={() => setBrowse("output_path")}
      />

      <div className="prefs-field">
        <div className="prefs-label">Terminal</div>
        <div className="term-grid">
          {TERMINALS.map((t) => (
            <button
              key={t.key}
              className={"term-card" + (settings.terminal === t.key ? " active" : "")}
              onClick={() => patch({ terminal: t.key })}
            >
              <TerminalIcon tint={t.tint} />
              <span>{t.label}</span>
            </button>
          ))}
        </div>
        {settings.terminal === "wsl" && (
          <input
            className="prefs-input"
            placeholder="WSL distro (optional, e.g. Ubuntu)"
            value={settings.wsl_distro}
            onChange={(e) => setSettings({ ...settings, wsl_distro: e.target.value })}
            onBlur={(e) => patch({ wsl_distro: e.target.value })}
          />
        )}
      </div>

      <div className="prefs-field">
        <div className="prefs-label">Build command</div>
        <input
          className="prefs-input"
          placeholder="e.g. make 0"
          value={settings.build_command}
          onChange={(e) => setSettings({ ...settings, build_command: e.target.value })}
          onBlur={(e) => patch({ build_command: e.target.value })}
        />
        <div className="prefs-hint">
          What you'd type in that terminal. A script works too, such as ./build.sh.
        </div>
      </div>

      <div className="prefs-field">
        <div className="prefs-label">Clean command</div>
        <input
          className="prefs-input"
          placeholder="e.g. make clean"
          value={settings.clean_command}
          onChange={(e) => setSettings({ ...settings, clean_command: e.target.value })}
          onBlur={(e) => patch({ clean_command: e.target.value })}
        />
        <div className="prefs-hint">
          Runs before each test build, so objects from the previous build can't end up in
          the next one.
        </div>
      </div>

      <LogFolder />

      {note && <div className="ai-prov-toast">{note}</div>}

      {browse && (
        <FolderPicker
          mode="folder"
          title={BROWSE_TITLES[browse]}
          onCancel={() => setBrowse(null)}
          onConfirm={onBrowsed}
        />
      )}
    </div>
  );
}

// Per user and computer, unlike the paths above, which are the project's.
function LogFolder() {
  const [config, setConfig] = useState<{ log_dir: string; file: string; on: boolean; problem: string }>({
    log_dir: "",
    file: "",
    on: false,
    problem: "",
  });
  const [error, setError] = useState<string | null>(null);
  const [browse, setBrowse] = useState(false);
  useEffect(() => {
    api.get<typeof config>("/log/config").then(setConfig).catch(() => {});
  }, []);
  async function save(log_dir: string) {
    if (log_dir.trim() === config.log_dir && !config.problem) return;
    try {
      setConfig(await api.put<typeof config>("/log/config", { log_dir }));
      setError(null);
      refreshUiLog();
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : (e as Error).message);
    }
  }
  return (
    <>
      <PathField
        label="Log folder (this computer)"
        hint="Empty: no logs. Otherwise the app writes text files here, in a folder per day: what you did, what the app did and how long it took, how the project's data fits, every AI conversation, and everything sent to winIDEA. Send the day's folder along when something doesn't work. The files aren't encrypted. They hold names, paths, your changes and code the AI read. Passwords and keys are left out."
        value={config.log_dir}
        placeholder="/path/to/logs"
        onChange={save}
        onBrowse={() => setBrowse(true)}
      />
      {config.problem === "full" && (
        <div className="prefs-hint err">The log reached its size limit. Restart the app to go on in a new file.</div>
      )}
      {config.problem === "unreachable" && (
        <div className="prefs-hint err">The folder can't be written to at the moment. The app keeps trying.</div>
      )}
      {config.file && !config.problem && <div className="prefs-hint">Writing to {config.file}</div>}
      {error && <div className="prefs-hint err">{error}</div>}
      {browse && (
        <FolderPicker
          mode="folder"
          title="Choose the folder for the logs"
          onCancel={() => setBrowse(false)}
          onConfirm={(path) => {
            setBrowse(false);
            save(path);
          }}
        />
      )}
    </>
  );
}

function PathField({
  label,
  hint,
  value,
  placeholder,
  onChange,
  onBrowse,
}: {
  label: string;
  hint: string;
  value: string;
  placeholder: string;
  onChange: (v: string) => void;
  onBrowse: () => void;
}) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  return (
    <div className="prefs-field">
      <div className="prefs-label">{label}</div>
      <div className="path-row">
        <input
          className="prefs-input"
          placeholder={placeholder}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={() => onChange(draft)}
        />
        <button className="path-browse" onClick={onBrowse}>
          Browse…
        </button>
      </div>
      <div className="prefs-hint">{hint}</div>
    </div>
  );
}
