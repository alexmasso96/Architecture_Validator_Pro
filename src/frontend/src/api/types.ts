// Types mirroring the FastAPI worker's JSON shapes (backend/routers/*).

export type ProjectMode = "exclusive" | "view";

export interface ProjectStatus {
  open: boolean;
  path: string | null;
  mode: ProjectMode | null;
  can_edit: boolean;
  active_model: string | null;
  active_release: string | null;
  active_release_id?: number | null;
  active_release_is_baseline?: boolean;
  active_model_in_release?: boolean; // false: the open baseline has no ports of the open model
  model_count: number;
  release_count: number;
  lock_info: Record<string, unknown> | null;
  lock_lost: boolean;
  tracked?: boolean;
}

export interface ModelInfo {
  id: number;
  name: string;
  status: string;
  is_deleted: boolean;
  sort_order: number;
  is_active: boolean;
  row_count: number;
}

export interface ModelsResponse {
  models: ModelInfo[];
  active_model_id: number | null;
}

export interface ColumnSpec {
  name: string;
  type: string; // logic_key — e.g. "Port Search", "PortStateColumn", "MatchColumn"
  visible: boolean | null; // true=Show, false=Hide, null=Auto (Init/Cyclic)
  width: number;
}

// Per ReleaseResultColumn: which release it tracks and the flags that drive
// value derivation + edit-gating (set by the backend).
export interface ResultColumnMeta {
  name: string;
  release_id: number;
  release_name: string;
  is_active: boolean;
  is_baselined: boolean;
}

// Call-tree Test column: bound to one release + one function Match column.
export interface TestColumnMeta {
  name: string;
  release_id: number;
  release_name: string;
  match_col: string;
  strict: boolean;
  is_active: boolean;
  is_baselined: boolean;
}

// GET /api/models/{id}/calltree-tests — per Test column, for the active model.
export interface TestColumnStatus extends TestColumnMeta {
  has_code_map: boolean;
  code_map_built_at: string;
  has_objects: boolean;
}

// GET /models/{id}/main-functions?col_name= — a model's main function(s)
// checked against a Test column's release call tree.
export interface MainFunctionsInfo {
  model_id: number;
  functions: string[];
  found: string[];
  missing: string[];
  has_code_map: boolean;
  needs_input: boolean;
  release_name: string;
  suggestions: { name: string; covers: number; total: number }[];
}

export interface ColumnsResponse {
  columns: ColumnSpec[];
  result_columns?: ResultColumnMeta[];
  test_columns?: TestColumnMeta[];
}

// A cell is a dict; "text" is the displayed value, "widget_text" for dropdowns.
export interface Cell {
  text?: string;
  widget_text?: string;
  widget_style?: string;
  user_changed?: boolean;
  is_purple?: boolean;
  last_func?: string;
  /** #7: "import" = tool-populated and locked (explicit unlock required). */
  origin?: string;
  [k: string]: unknown;
}

export type Row = Record<string, Cell>;

export interface PortRow {
  row_index: number;
  cells: Row;
}

export interface PortsResponse {
  model_id: number;
  total: number;
  offset: number;
  limit: number;
  rows: PortRow[];
}

export interface ReleaseInfo {
  id: number;
  name: string;
  is_active?: boolean;
  selectable?: boolean;
  is_baseline?: boolean;
  elf_hash?: string | null;
  elf_path?: string | null;
  /** KI-02 provenance: "rust_elf_parser" | "pyelftools" | null (no ELF). */
  parser_backend?: string | null;
  has_source?: boolean;
  [k: string]: unknown;
}

export interface ReleasesResponse {
  releases: ReleaseInfo[];
  active_release_id: number | null;
}

// Release & Baseline Manager lineage (GET /api/releases/lineage). Includes
// soft-deleted nodes so the tree can keep their grid cells as spacers.
export interface LineageNode {
  id: number;
  name: string;
  is_baseline: boolean;
  is_deleted: boolean;
  is_active: boolean;
  parent_release_name: string | null;
  description: string;
  timestamp: string;
  row_count: number;
  elf_hash: string | null;
  parser_backend: string | null;
  has_source: boolean;
  /** Component symbol files (FBL, APP, …) attached to this release. */
  symbol_files?: SymbolFileTag[];
  grid_x: number;
  grid_y: number;
}

export interface SymbolFileTag {
  component: string;
  file_name: string;
}

// GET /api/releases/{id}/symbol-files
export interface SymbolFileInfo extends SymbolFileTag {
  elf_hash: string;
  elf_path: string;
  added_at: string;
  functions: number;
  variables: number;
  parser_backend: string | null;
  file_exists: boolean;
  /** Function names also defined by an earlier component (merged into it). */
  duplicates_of_earlier: number;
}

export interface SymbolFilesResponse {
  release_id: number;
  files: SymbolFileInfo[];
  is_frozen: boolean;
}

export interface LineageResponse {
  active_release_id: number | null;
  nodes: LineageNode[];
}

// Filesystem browse (dev folder picker; /api/fs)
export interface FsEntry {
  name: string;
  path: string;
  is_dir: boolean;
  is_arch: boolean;
}

export interface FsListResponse {
  path: string;
  parent: string | null;
  sep: string;
  entries: FsEntry[];
}

// Code Map (GET /api/codemap*) — mirrors backend/routers/codemap.py.
export interface CodeMapResponse {
  model_id: number;
  function_count: number;
  functions: string[];
  global_count: number;
  define_count: number;
}

export type GraphNodeType = "center" | "caller" | "callee" | "param";

export interface GraphNode {
  name: string;
  level: number; // <0 caller side, 0 focus (and its params), >0 callee side
  type: GraphNodeType;
  /** Param nodes only: how the focus function accesses the variable. */
  access?: "read" | "write" | "readwrite";
}

export interface GraphEdge {
  source: string;
  target: string;
  kind: "caller" | "callee" | "read" | "write";
  /** #6C: true when the .o dataset confirmed this edge (relocation/inlining). */
  verified?: boolean;
}

export interface CodeMapGraph {
  focus: string | null;
  nodes: GraphNode[];
  edges: GraphEdge[];
  total_nodes: number;
  truncated: boolean;
  max_nodes?: number;
  /** #6C: true when the code map was built against a .o enrichment dataset. */
  edge_verification?: boolean;
}

export interface GlobalMatch {
  name: string;
  type: string;
}

export interface FunctionDetail {
  name: string;
  address: number;
  size: number;
  signature: string | null;
  return_type: string | null;
  file: string | null;
  line_start: number | null;
  callers: string[];
  callees: string[];
  globals: GlobalMatch[];
  tooltip_html: string;
  /** Multi-symbol-file release: the component the address comes from. */
  component?: string | null;
  components?: string[];
}

export interface SourceResponse {
  name: string;
  file: string | null;
  line_start?: number;
  found: boolean;
  source: string;
  reason?: string;
}

// Change Log (GET /api/changelog*) — mirrors backend/routers/changelog.py.
export type DiffStatus = "modified" | "added" | "deleted" | string;

export interface ChangelogFile {
  file_path: string;
  status: DiffStatus;
}

export interface ChangelogResponse {
  model_id: number;
  diff_hash: string | null;
  files: ChangelogFile[];
  ai_change_log: string;
  ai_model: string;
  ai_at: string;
}

// ASPICE change-history log. Read-only, newest-first entries for the active
// release. Model History shows them all; Port History filters to one port.
export interface HistoryEntry {
  timestamp: string;
  user: string;
  model: string; // the model's name when the entry was recorded
  model_id: number | null; // stable attribution — survives model renames
  model_current: string; // the model's current name ("" if unknown)
  description: string;
}

export interface HistoryResponse {
  entries: HistoryEntry[];
  release_id: number | null;
  // Model-scoped queries only: entries recorded under a former model name that
  // can't be attributed to any model (renamed before renames were logged).
  unattributed: number;
}

// Aligned side-by-side diff. Each line is a [text, kind] pair; kind is one of
// "deleted" | "added" | "empty" | "header" | "unchanged".
export type DiffLineKind =
  | "deleted"
  | "added"
  | "empty"
  | "header"
  | "unchanged";
export type DiffLine = [string, DiffLineKind];

export interface FileDiffResponse {
  model_id: number;
  file_path: string;
  status: DiffStatus;
  old: DiffLine[];
  new: DiffLine[];
}

// Logical drives / volume roots (GET /api/fs/drives) — picker shortcuts.
export interface DriveEntry {
  name: string;
  path: string;
}

// Source-Level Test Code Injection (/api/injection/*) ----------------------
export interface TestProject {
  id: number;
  name: string;
  created_at: string;
  file_count: number;
  injection_count: number;
}

export interface TestProjectFile {
  rel_path: string;
  size: number;
  ext: string | null;
}

// One folder of the project folder on disk (Test Injection lists it lazily).
export interface ProjectTreeEntry {
  name: string;
  rel_path: string;
  is_dir: boolean;
  size: number;
}

export interface ProjectTree {
  folder: string; // "" when this PC has no project folder
  available: boolean;
  dir: string;
  entries: ProjectTreeEntry[];
}

// What a test project changes in a build: a file it replaces ("modified"), one
// it adds, or a file its hooks go into.
export interface ChangedFile {
  rel_path: string;
  size: number;
  status: "modified" | "added" | "hooks";
  hooks?: number;
  original_changed: boolean; // the original isn't the one the copy was made from
  hooks_lost: number; // hooks in a file that is replaced as a whole
}

export interface SourceFileInfo {
  rel_path: string;
  size: number;
  ext: string | null;
}

// A hook, annotated by the backend with its live resolution. confidence is out
// of 4: 4 = both anchors, 3 = single anchor, 0 = conflict (render a placeholder).
export interface InjectionHook {
  id: number;
  test_project_id: number;
  src_file_path: string;
  function_name: string;
  line_above_code: string;
  line_below_code: string;
  injected_code: string;
  offset_lines: number;
  created_at: string;
  resolved_index: number | null;
  confidence: number;
  anchor: "both" | "above" | "below" | "none";
  reason?: "" | "pair" | "unsure" | "changed" | "inside"; // why it's a conflict despite its anchors
}

export interface ResolveResult {
  index: number | null;
  confidence: number;
  anchor: "both" | "above" | "below" | "none";
}

export interface ShiftResult {
  ok: boolean;
  reason?: string;
  index?: number;
  line_above_code?: string;
  line_below_code?: string;
  offset_lines?: number;
}

export type TerminalKind = "cmd" | "powershell" | "bash" | "wsl";

export interface BuildSettings {
  terminal: TerminalKind;
  wsl_distro: string;
  build_command: string;
  build_cwd: string;
  source_path: string;
  clean_command: string;
  output_path: string;
}

export interface SourceFunction {
  name: string;
  rel_path: string;
  line: number;
}

// Overnight queue — mirrors Logic_AI_Queue.py.
export type QueueKind = "generate" | "target" | "target_run";
export type QueueStatus = "waiting" | "running" | "done" | "partly" | "failed" | "stopped";
export interface QueueItem {
  id: string;
  kind: QueueKind;
  title: string;
  params: Record<string, unknown>;
  status: QueueStatus;
  log: string[];
  started_at?: string;
  finished_at?: string;
  error?: string;
  answer?: string;
  result?: string;
  usage?: { input_tokens?: number; output_tokens?: number; cached_tokens?: number; credits?: number };
  tests?: { id: number; key: string; title: string; what: string }[];
}
export interface QueueView {
  items: QueueItem[];
  run: {
    status?: QueueStatus;
    start_at?: string | null;
    stop_at?: string | null;
    max_credits?: number | null;
    began_at?: string;
    ended_at?: string;
    credits?: number;
    note?: string;
  };
  can_edit: boolean;
}

// Hooks from sources that already have the test code in them — mirrors
// ImportPlan.summary() in Application_Logic/Logic_Hook_Import.py.
export type HookImportMode = "hooks" | "file" | "new" | "skip";
export interface HookImportFile {
  rel_path: string;
  status: "hooks" | "file" | "new";
  modes: HookImportMode[];
  mode: HookImportMode; // what's done with it unless the user picks another
  hooks: number;
  added: number;
  removed: number;
  note: string;
  warning: string;
}
export interface HookImportPlan {
  plan_id: string;
  folder: string;
  original_folder: string;
  info: {
    same: number;
    unread: number;
    outside: number;
    missing: number;
    last: { hooks: number; files: number; file_names: string[]; edited: string[] };
  };
  files: HookImportFile[];
}

export interface HelperImportPreview {
  rel_path: string;
  replaces_source: boolean;
}

// Test Builds (#15) — mirrors backend/routers/test_builds.py.
// A build's settings. Empty means "use the project's" (Preferences → Paths).
export interface TestBuildSettings {
  build_command: string;
  build_cwd: string;
  clean_command: string;
  terminal: TerminalKind | "";
  wsl_distro: string;
  source_dir: string;
  output_dir: string;
}

export interface TestBuild extends TestBuildSettings {
  id: number;
  release_id: number;
  test_project_id: number | null;
  name: string;
  is_main: boolean;
  capture_status: string;
  captured_at: string;
  files: number;
  size: number;
  // What the build actually uses: its own settings, else the project's.
  effective: TestBuildSettings;
}

export interface TrackedArtifact {
  path: string;
  is_folder: boolean;
  include_patterns: string;
  exclude_patterns: string;
  role: string;
}

export interface CleanLockStatus {
  ok: boolean;
  missing: string[];
  message: string;
  release_id: number;
  release_name: string;
}

export interface PreflightReport {
  items: { test_build_id: number | null; build_name: string; release_id: number }[];
  problems: {
    test_build_id: number | null;
    build_name: string;
    release_id: number | null;
    problem: string;
  }[];
  warnings: { build_name: string; warning: string }[];
  locks: CleanLockStatus[];
}

export interface BuildRunItem {
  id: number;
  build_name: string;
  status: string;
  returncode: number | null;
  message: string;
  conflicts: unknown[];
  has_log: boolean;
}

export interface BuildRun {
  id: number;
  started_at: string;
  ended_at: string;
  username: string;
  status: string;
  items: BuildRunItem[];
}

export interface MappedStatus {
  folder: string;
  build_id: number | null;
  build_name: string | null;
  release_name: string | null;
  warning: string;
  interrupted: { target: string; release: string; previous: string } | null;
  targets: { id: number; name: string; is_main: boolean }[];
}

// Sync (#16) — mirrors backend/routers/sync.py.
export interface SyncStatus {
  state?: string;
  message?: string;
  last_synced?: string;
  revision?: number;
  by?: string;
  percent?: number | null;
}

export interface SyncOverview {
  worker_running: boolean;
  current: SyncStatus | null;
  hold_by: string | null;
}

// AI providers (GET /api/ai/providers) — mirrors backend/routers/ai.py.
export interface AIModel {
  id: string;
  name?: string;
  context_tokens?: number;
  [k: string]: unknown;
}

export interface SelfHostedEndpoint {
  base_url: string;
  default_base_url: string;
  supports_tools: boolean;
  use_proxy: boolean;
  num_ctx?: number | null;
  has_api_key: boolean;
}

// One model server in a Copilot CLI file (POST /api/ai/cli-file).
export interface CLIFileServer {
  name: string;
  base_url: string;
  models: Record<string, Record<string, unknown>>;
  supports_tools: boolean;
  has_key: boolean;
  /** Why the app can't use it, or null. */
  problem: string | null;
}

export interface AIProvider {
  id: string;
  label: string;
  configured: boolean;
  supports_tools: boolean;
  models: AIModel[];
  /** "self_hosted" = Ollama / vLLM, configured by base URL. */
  kind?: "cloud" | "self_hosted";
  endpoint?: SelfHostedEndpoint;
  /** Copilot only: github.com, or the GitHub Enterprise host it signs in to. */
  github_host?: string;
}

export interface ProvidersResponse {
  providers: AIProvider[];
}

export interface AIPrompts {
  rules: string;
  prompt: string;
  chat_rules: string;
}

export interface MindmapMeta {
  source_hash: string | null;
  diff_hash: string | null;
  builder_version: string | null;
  char_count: number | null;
  updated_at: string | null;
}

export interface MindmapStatus {
  model_id: number | null;
  release_id: number | null;
  has_mindmap: boolean;
  /** The release's project-wide map exists (built with every mind map run). */
  has_project_map?: boolean;
  has_source?: boolean;
  meta: MindmapMeta | null;
}

export interface CompareRelease {
  previous_release_id: number | null;
  default_previous_release_id: number | null;
}

// Test Case Design (/api/testdesign/*) — mirrors backend/routers/testdesign.py.
export interface TestDesignSettings {
  project_title: string;
  design_template: string;
  operation_grouping: string; // "grouped" | "independent"
}

export interface TestDesignPreview {
  row_count: number;
  unit_label: string; // "Port" | "Row"
  index: number;
  title: string;
  body: string;
  status: string; // "ok" | "empty" | "retired" | "deleted"
  message: string;
}

export interface TestDesignSuggestions {
  completions: string[];
  prefix: string;
}

export interface TestDesignExportResult {
  output_dir: string;
  files: string[];
  file_count: number;
}

// Parsed HLT design file (POST /api/ai/parse-hlt).
export interface HltTestCase {
  index: number;
  id: string;
  title: string;
  raw: string;
  has_lowlevel: boolean;
}

export interface HltParseResult {
  model_name: string;
  title: string;
  path: string;
  test_cases: HltTestCase[];
}

// SSE event payload off /api/events
export interface BusEvent {
  event: string; // "db-changed" | "lock" | "job" | ...
  data: Record<string, unknown>;
}

// A background-job snapshot streamed over the "job" SSE event (mirrors
// backend/jobs.py Job.to_dict). `progress` is 0..100 or null (indeterminate).
export type JobStatus = "queued" | "running" | "done" | "failed" | "cancelled";

export interface JobPayload {
  job_id: string;
  kind: string;
  status: JobStatus;
  progress: number | null;
  message: string;
  error?: string;
  /** What the job returned, once it is done (or was cancelled part way). */
  result?: unknown;
}

// ---------------------------------------------------------------------------
// AI Chat: model info, context, credits, history, agents
// ---------------------------------------------------------------------------
export interface AIModelInfo {
  id: string;
  context_tokens: number;
  /** Ollama: where context_tokens comes from. "server": set there for the model,
   *  or its default; "settings": AI Settings; "app": the server's is unknown or
   *  too small, so the app's default. */
  context_source?: "server" | "settings" | "app";
  /** Ollama: the largest window the model takes. */
  max_context_tokens?: number | null;
  max_output_tokens?: number | null;
  /** Effort levels the model takes ([] = no effort setting). */
  efforts: string[];
  tools: boolean;
  /** Ollama: the context window is set per chat (num_ctx). */
  configurable_context: boolean;
}

export interface ChatContextBreakdown {
  system: number;
  mind_map: number;
  tools: number;
  history: number;
  total: number;
  window: number;
  has_source: boolean;
  has_mind_map: boolean;
  project_open: boolean;
  agent?: string;
  tool_names: string[];
  dropped?: number;
}

export interface CopilotQuota {
  entitlement: number;
  remaining: number;
  used: number;
  unlimited: boolean;
  percent_remaining: number;
  has_quota: boolean;
  overage_count: number;
}

export interface ProviderUsage {
  kind: "quota" | "tokens" | "local";
  signed_in?: boolean;
  plan?: string;
  sku?: string;
  reset_date?: string;
  token_based_billing?: boolean;
  quotas?: Record<string, CopilotQuota>;
}

export interface ChatToolUse {
  name: string;
  args: Record<string, unknown>;
  chars?: number;
  preview?: string;
  error?: boolean;
}

/** Result of the generate_tests job. */
export interface TestGenerationResult {
  output_path: string | null;
  cases: number;
  failed: { id: string; title: string; error: string }[];
  stopped: boolean;
  usage: { input_tokens?: number; output_tokens?: number; cached_tokens?: number; credits?: number };
}

export interface ChatUsage {
  input_tokens: number;
  output_tokens: number;
  /** The part of input_tokens read from the provider's cache, which costs a
   *  fraction of new input. */
  cached_tokens?: number;
  requests: number;
  /** Copilot credits spent: "ai_credits" as Copilot reported them, or by quota
   *  id when they are the change in the balance. */
  credits?: Record<string, number>;
  /** The last request's prompt size: what the conversation fills now. */
  last_input_tokens?: number;
}

export interface ChatTurn {
  id: string;
  role: "user" | "assistant";
  content: string;
  provider_id?: string;
  model?: string;
  agent_id?: string;
  effort?: string | null;
  tools?: ChatToolUse[];
  usage?: ChatUsage;
  error?: string;
  /** History trimmed to fit the window for this answer. */
  dropped?: number;
  ts?: string;
}

export interface ChatSettings {
  effort: string | null;
  num_ctx: number | null;
  context_limit: number | null;
  max_output_tokens: number | null;
  ground: boolean;
  map_scope: "model" | "project";
  use_tools: boolean;
}

export interface ChatSession {
  id: string;
  title?: string;
  provider_id: string;
  model: string;
  agent_id: string;
  settings: Partial<ChatSettings>;
  usage: Partial<ChatUsage>;
  messages: ChatTurn[];
  created_at?: string;
  updated_at?: string;
}

export interface ChatSessionSummary {
  id: string;
  title: string;
  created_at?: string;
  updated_at?: string;
  provider_id: string;
  model: string;
  agent_id: string;
  message_count: number;
  usage: Partial<ChatUsage>;
}

export interface ChatAgent {
  id: string;
  name: string;
  description: string;
  instructions: string;
  /** null = every tool. */
  tools: string[] | null;
  model: string;
  source: "builtin" | "project";
  file?: string;
}

export interface ChatRule {
  id: string;
  name: string;
  description: string;
  /** Comma-separated globs; "" = every request. */
  apply_to: string;
  body: string;
  enabled: boolean;
  file?: string;
}

export interface AgentsResponse {
  agents: ChatAgent[];
  rules: ChatRule[];
  default_agent_id: string;
  tools: string[];
}

// ---------------------------------------------------------------------------
// Target Tests (architecture tests on the real ECU through winIDEA)
// ---------------------------------------------------------------------------
export type TargetTestStatus = "draft" | "approved";
export type TargetVerdict = "passed" | "failed" | "error" | "stopped";

export interface TargetTestResultSummary {
  id: number;
  test_id: number;
  version: number;
  approved: boolean;
  release_id: number | null;
  verdict: TargetVerdict;
  message: string;
  started_at: string;
  duration_ms: number;
  username: string;
  target_info: Record<string, string>;
}

export interface TargetStep {
  line: number;
  call: string;
  args: unknown[];
  t_ms: number;
  result?: unknown;
  error?: string;
}

export interface TargetExpectation {
  line: number;
  call: string;
  args: unknown[];
  ok: boolean;
  actual: unknown;
  message: string;
}

export interface TargetCheck {
  name: string;
  ok: boolean | null;
  detail?: string;
}

export interface TargetTestResult extends TargetTestResultSummary {
  evidence: { steps: TargetStep[]; expectations: TargetExpectation[]; checks: TargetCheck[] };
}

// A test suite is an architecture model. model_id null: tests whose model is gone.
export interface TargetSuite {
  model_id: number | null;
  name: string;
  status: string;
  deleted: boolean;
}

export interface TargetTestSummary {
  id: number;
  test_key: string;
  title: string;
  port: string;
  requirement: string;
  model_id: number | null;
  version: number;
  approved_version: number | null;
  approved_by: string;
  approved_at: string;
  updated_at: string;
  status: TargetTestStatus;
  has_proposal: boolean;
  last_result: TargetTestResultSummary | null;
}

export interface TargetTestVersion {
  version: number;
  origin: "ai" | "user" | "revert";
  author: string;
  note: string;
  created_at: string;
}

export interface TargetTestDetail extends TargetTestSummary {
  code: string;
  origin: string;
  rationale: string;
  pending_code: string;
  pending_rationale: string;
  approved_code: string;
  issues: { line: number; message: string }[];
  versions: TargetTestVersion[];
  results: TargetTestResultSummary[];
}

export interface TargetConfig {
  kind: "winidea" | "simulator";
  workspace: string;
  winidea_dir: string;
  probe: string;
  test_timeout_s: number;
  /** Folder for the diagnostic logs; "" writes none. */
  log_dir: string;
  busy?: string | null;
}

export interface TargetCheckReport {
  ok: boolean;
  message: string;
  checks: TargetCheck[];
  info?: Record<string, string>;
}

export interface TargetSnapshot {
  status: { state: string; function?: string | null; file?: string | null; line?: number | null };
  call_stack: string[];
  call_stack_error?: string;
  watches: Record<string, string>;
  registers: Record<string, string>;
}
