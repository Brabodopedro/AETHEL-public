import React, { useCallback, useEffect, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";

type Setting = {
  id: number;
  key: string;
  value: string;
  value_type: string;
  is_secret: boolean;
  created_at: string;
  updated_at: string;
};

type PathCheck = {
  path: string;
  exists: boolean;
  created: boolean;
  readable: boolean;
  writable: boolean;
  ok: boolean;
  error: string | null;
};

type RenderOutput = {
  id: number;
  video_id: number;
  output_type: string;
  status: string;
  title: string | null;
  description: string | null;
  hashtags_json: string[] | null;
  tags_json: string[] | null;
  metadata_source: string | null;
  output_path: string | null;
  thumbnail_path: string | null;
  duration_seconds: number | null;
  resolution: string | null;
  publication_status: string | null;
  youtube_video_id: string | null;
  youtube_url: string | null;
  created_at: string;
  updated_at: string;
};

type RenderOutputList = {
  items: RenderOutput[];
  page: number;
  page_size: number;
  total: number;
};

type ResetOptions = {
  clear_database: boolean;
  reset_sequences: boolean;
  clear_redis: boolean;
  clear_shorts: boolean;
  clear_completos: boolean;
  clear_workdir: boolean;
  clear_processed: boolean;
  clear_failed: boolean;
  move_processed_back_to_input: boolean;
};

type YouTubeStatus = {
  configured: boolean;
  connected: boolean;
  client_secrets_present: boolean;
  token_present: boolean;
  channel_title: string | null;
  channel_id: string | null;
  redirect_uri: string;
  upload_enabled: boolean;
  privacy_status: string;
  connection_error?: string | null;
};

type YouTubeUploadQueueStatus = {
  pending_count: number;
  uploaded_count: number;
  queue_waiting: number;
  queue_scheduled: number;
  queue_running: number;
  active_render_output_id: number | null;
  limit_backoff_seconds: number;
  catchup_mode: boolean;
  catchup_threshold: number;
  catchup_interval_seconds: number;
  interval_short_seconds: number;
  interval_long_seconds: number;
  limit_retry_seconds: number;
  success_cooldown_seconds?: number;
  attempt_interval_seconds?: number;
  next_render_output_id?: number | null;
  seconds_until_next_upload?: number;
  next_upload_at?: string | null;
  scheduled_job_at?: string | null;
  scheduled_job_overdue_seconds?: number;
};

type YouTubeUploadItem = {
  id: number;
  video_id: number;
  output_type: string;
  status: string;
  title: string | null;
  youtube_video_id: string | null;
  youtube_url: string | null;
  error_message: string | null;
  updated_at: string;
};

type YouTubeUploadLogEntry = {
  at: string;
  level: string;
  render_output_id: number;
  output_type: string;
  status: string;
  message: string;
};

type YouTubeUploadActivity = {
  queue: YouTubeUploadQueueStatus;
  items: YouTubeUploadItem[];
  logs: YouTubeUploadLogEntry[];
};

type CleanupMode = "success_only" | "older_than" | "all";

type CleanupWorkdirResponse = {
  ok: boolean;
  mode: string;
  root: string;
  paths_cleaned: string[];
  files_deleted: number;
  dirs_deleted: number;
  bytes_freed: number;
  files_kept: number;
  reason: string;
};

type PipelineStatus = {
  running: boolean;
  queues: Record<string, number>;
  active_videos: number;
  ready_for_upload: number;
  uploaded_youtube: number;
};

const PUBLICATION_STATUS_LABELS: Record<string, string> = {
  NOT_READY: "Not ready",
  READY_FOR_REVIEW: "Ready for review",
  APPROVED: "Approved",
  UPLOADED_PRIVATE: "Uploaded (private)",
  UPLOADED_PUBLIC: "Uploaded (public)",
  FAILED: "Failed",
};

const API_URL = import.meta.env.VITE_API_URL || "http://localhost:8000";

function formatApiError(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => (typeof item === "object" && item && "msg" in item ? String(item.msg) : String(item)))
      .join("; ");
  }
  if (detail && typeof detail === "object" && "message" in detail) {
    return String((detail as { message: unknown }).message);
  }
  return fallback;
}

function formatDuration(seconds: number): string {
  if (seconds <= 0) return "agora";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min`;
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  return m > 0 ? `${h}h ${m}min` : `${h}h`;
}

function formatDateTime(iso: string): string {
  try {
    return new Date(iso).toLocaleString("pt-BR");
  } catch {
    return iso;
  }
}

const sections = [
  {
    title: "Paths",
    keys: [
      ["AETHEL_INPUT_DIR", "Input folder"],
      ["AETHEL_OUTPUT_DIR", "Output folder"],
      ["AETHEL_WORKDIR", "Workdir folder"],
      ["AETHEL_PROCESSED_DIR", "Processed folder"],
      ["AETHEL_FAILED_DIR", "Failed folder"],
      ["AETHEL_ASSETS_DIR", "Assets folder"]
    ]
  },
  {
    title: "Pipeline",
    keys: [
      ["AETHEL_AUTORUN", "Autorun"],
      ["AETHEL_SHORTS_ENABLED", "Enable shorts"],
      ["AETHEL_SHORTS_PER_VIDEO", "Shorts per video"],
      ["AETHEL_SHORTS_MIN_SECONDS", "Shorts min seconds"],
      ["AETHEL_SHORTS_MAX_SECONDS", "Shorts max seconds"],
      ["AETHEL_SHORTS_FORMAT", "Shorts format"],
      ["AETHEL_LONG_ENABLED", "Enable long summary"],
      ["AETHEL_LONG_MIN_SECONDS", "Long min seconds"],
      ["AETHEL_LONG_MAX_SECONDS", "Long max seconds"],
      ["AETHEL_LONG_FORMAT", "Long format"],
      ["AETHEL_CAPTIONS_ENABLED", "Enable captions"]
    ]
  },
  {
    title: "YouTube",
    keys: [
      ["AETHEL_YOUTUBE_ENABLED", "Enable YouTube upload"],
      ["AETHEL_YOUTUBE_UPLOAD_SUCCESS_COOLDOWN_SECONDS", "Pause after successful upload (sec, 7200 = 2h)"],
      ["AETHEL_YOUTUBE_UPLOAD_ATTEMPT_INTERVAL_SECONDS", "Retry when YouTube blocks (sec, 600 = 10min)"],
      ["AETHEL_YOUTUBE_UPLOAD_CATCHUP_INTERVAL_SECONDS", "Legacy — use attempt interval above"],
      ["AETHEL_YOUTUBE_UPLOAD_INTERVAL_SHORT_SECONDS", "Legacy — use success cooldown above"],
      ["AETHEL_YOUTUBE_UPLOAD_INTERVAL_LONG_SECONDS", "Legacy — use success cooldown above"],
      ["AETHEL_YOUTUBE_UPLOAD_LIMIT_RETRY_SECONDS", "Legacy — use attempt interval above"],
      ["AETHEL_YOUTUBE_UPLOAD_AS_DRAFT", "Draft mode (upload as unlisted, not private)"],
      ["AETHEL_YOUTUBE_PRIVACY_STATUS", "Privacy when draft mode is off (unlisted/private/public)"],
      ["AETHEL_YOUTUBE_CATEGORY_ID", "Category ID"],
      ["AETHEL_YOUTUBE_OAUTH_REDIRECT_URI", "OAuth redirect URI"]
    ],
    youtubePanel: true
  },
  {
    title: "TikTok",
    keys: [
      ["AETHEL_TIKTOK_ENABLED", "Enable TikTok upload"],
      ["AETHEL_TIKTOK_UPLOAD_MODE", "Upload mode"],
      ["AETHEL_TIKTOK_SHORTS_ONLY", "Shorts only"]
    ],
    actions: ["Connect TikTok", "Test connection"]
  },
  {
    title: "LLM",
    keys: [
      ["AETHEL_LLM_MODE", "LLM mode"],
      ["AETHEL_LOCAL_LLM_ENABLED", "Local LLM enabled"],
      ["AETHEL_LOCAL_LLM_BASE_URL", "Local LLM base URL"],
      ["AETHEL_LOCAL_LLM_MODEL", "Local LLM model"],
      ["AETHEL_OPENAI_ENABLED", "OpenAI enabled"],
      ["AETHEL_OPENAI_MODEL", "OpenAI model"]
    ]
  },
  {
    title: "System",
    keys: [
      ["AETHEL_WATCHER_INTERVAL_SECONDS", "Watcher interval seconds"],
      ["AETHEL_ACCEPTED_EXTENSIONS", "Accepted extensions"],
      ["AETHEL_MAX_RETRIES", "Max retries"],
      ["AETHEL_LOG_LEVEL", "Log level"],
      ["AETHEL_WORKDIR_CLEANUP_ENABLED", "Workdir cleanup enabled"],
      ["AETHEL_WORKDIR_KEEP_DEBUG_FILES", "Keep debug files"],
      ["AETHEL_WORKDIR_KEEP_ANALYSIS_JSON", "Keep analysis JSON"],
      ["AETHEL_WORKDIR_KEEP_EDL_JSON", "Keep EDL JSON"],
      ["AETHEL_WORKDIR_CLEANUP_AFTER_SUCCESS", "Cleanup after success"],
      ["AETHEL_WORKDIR_CLEANUP_AFTER_FAILURE", "Cleanup after failure"],
      ["AETHEL_WORKDIR_MAX_AGE_HOURS", "Workdir max age hours"]
    ]
  }
] as const;

function App() {
  const [activePage, setActivePage] = useState<"Dashboard" | "Videos" | "Settings">("Settings");
  const [settings, setSettings] = useState<Record<string, Setting>>({});
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pathResults, setPathResults] = useState<Record<string, PathCheck> | null>(null);
  const [showResetModal, setShowResetModal] = useState(false);
  const [showCleanupModal, setShowCleanupModal] = useState(false);

  const settingList = useMemo(() => Object.values(settings), [settings]);

  useEffect(() => {
    loadSettings();
  }, []);

  async function loadSettings() {
    setLoading(true);
    setError(null);
    try {
      const response = await fetch(`${API_URL}/settings`);
      if (!response.ok) {
        throw new Error(`GET /settings failed with ${response.status}`);
      }
      const data = (await response.json()) as Setting[];
      setSettings(Object.fromEntries(data.map((setting) => [setting.key, setting])));
      setDrafts(Object.fromEntries(data.map((setting) => [setting.key, setting.value])));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load settings");
    } finally {
      setLoading(false);
    }
  }

  async function saveSetting(key: string) {
    const setting = settings[key];
    if (!setting) return;

    setMessage(null);
    setError(null);
    try {
      const response = await fetch(`${API_URL}/settings/${encodeURIComponent(key)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          value: coerceDraftValue(drafts[key] ?? "", setting.value_type),
          value_type: setting.value_type,
          is_secret: setting.is_secret
        })
      });
      if (!response.ok) {
        throw new Error(`PUT /settings/${key} failed with ${response.status}`);
      }
      const updated = (await response.json()) as Setting;
      setSettings((current) => ({ ...current, [key]: updated }));
      setDrafts((current) => ({ ...current, [key]: updated.value }));
      setMessage(`${key} saved`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save setting");
    }
  }

  async function testPaths() {
    setMessage(null);
    setError(null);
    try {
      const response = await fetch(`${API_URL}/settings/test-paths`, { method: "POST" });
      if (!response.ok) {
        throw new Error(`POST /settings/test-paths failed with ${response.status}`);
      }
      const data = (await response.json()) as { ok: boolean; results: Record<string, PathCheck> };
      setPathResults(data.results);
      setMessage(data.ok ? "Path checks passed" : "Some path checks failed");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to test paths");
    }
  }

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">AETHEL</div>
        {["Dashboard", "Videos", "Settings"].map((item) => (
          <button
            key={item}
            className={activePage === item ? "nav-item active" : "nav-item"}
            onClick={() => setActivePage(item)}
          >
            {item}
          </button>
        ))}
      </aside>
      <div className="workspace">
        <header className="header">
          <div>
            <h1>{activePage}</h1>
            <p>Autonomous video production control surface</p>
          </div>
          <span className="status">API {API_URL}</span>
        </header>
        <main className="content">
          {activePage === "Settings" && (
            <SettingsPage
              loading={loading}
              settings={settings}
              drafts={drafts}
              settingList={settingList}
              message={message}
              error={error}
              pathResults={pathResults}
              onDraftChange={(key, value) => setDrafts((current) => ({ ...current, [key]: value }))}
              onSave={saveSetting}
              onRefresh={loadSettings}
              onTestPaths={testPaths}
              onOpenCleanup={() => setShowCleanupModal(true)}
              onOpenReset={() => setShowResetModal(true)}
            />
          )}
          {activePage === "Videos" && <VideosPage />}
          {activePage === "Dashboard" && <PipelineDashboard />}
        </main>
      </div>

      {showResetModal && <ResetModal onClose={() => setShowResetModal(false)} />}
      {showCleanupModal && <CleanupWorkdirModal onClose={() => setShowCleanupModal(false)} />}
    </div>
  );
}

function PipelineDashboard() {
  const [status, setStatus] = useState<PipelineStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [actionLoading, setActionLoading] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await fetch(`${API_URL}/pipeline/status`);
      if (!res.ok) throw new Error(`Status failed: ${res.status}`);
      setStatus((await res.json()) as PipelineStatus);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load pipeline status");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = window.setInterval(load, 5000);
    return () => window.clearInterval(timer);
  }, [load]);

  async function startPipeline() {
    setActionLoading(true);
    setMessage(null);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/pipeline/start`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error((data as { detail?: string }).detail ?? "Start failed");
      setMessage((data as { message?: string }).message ?? "Automação iniciada");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Start failed");
    } finally {
      setActionLoading(false);
    }
  }

  async function scanInputNow() {
    setActionLoading(true);
    setMessage(null);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/pipeline/scan-input`, { method: "POST" });
      const data = await res.json();
      const payload = data as { ok?: boolean; message?: string; detail?: string };
      if (!res.ok) throw new Error(payload.detail ?? "Scan failed");
      if (payload.ok === false) {
        setError(payload.message ?? "Não foi possível escanear a pasta input");
        return;
      }
      setMessage(payload.message ?? "Scan da pasta input solicitado");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Scan failed");
    } finally {
      setActionLoading(false);
    }
  }

  async function pausePipeline() {
    setActionLoading(true);
    setMessage(null);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/pipeline/pause`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error((data as { detail?: string }).detail ?? "Pause failed");
      setMessage((data as { message?: string }).message ?? "Automação pausada");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Pause failed");
    } finally {
      setActionLoading(false);
    }
  }

  if (loading && !status) {
    return <div className="empty">Carregando status do pipeline…</div>;
  }

  const running = status?.running ?? false;
  const queueTotal = status
    ? Object.values(status.queues).reduce((sum, n) => sum + n, 0)
    : 0;

  return (
    <div className="pipeline-dashboard">
      <section className="panel pipeline-hero">
        <div className="pipeline-hero-top">
          <div>
            <h2>Automação AETHEL</h2>
            <p>
              Controla detecção de vídeos na pasta input e o processamento completo
              até upload no YouTube.
            </p>
          </div>
          <span className={running ? "badge badge-ok pipeline-badge" : "badge badge-neutral pipeline-badge"}>
            {running ? "● RODANDO" : "○ PAUSADO"}
          </span>
        </div>
        <div className="pipeline-actions">
          <button
            className="btn-start"
            onClick={startPipeline}
            disabled={actionLoading || running}
            title={running ? "Automação já está ativa" : "Retoma detecção de vídeos na pasta input"}
          >
            {actionLoading && !running ? "…" : "▶ Iniciar automação"}
          </button>
          <button
            className="btn-pause"
            onClick={pausePipeline}
            disabled={actionLoading || !running}
            title={!running ? "Automação já está pausada" : "Pausa novos vídeos e adia jobs enfileirados"}
          >
            {actionLoading && running ? "…" : "⏸ Pausar automação"}
          </button>
          <button
            onClick={scanInputNow}
            disabled={actionLoading || !running}
            title={!running ? "Inicie a automação antes de escanear" : "Força scan imediato da pasta input"}
          >
            Escanear input
          </button>
          <button onClick={load} disabled={actionLoading}>Atualizar</button>
        </div>
        {message && <div className="notice success">{message}</div>}
        {error && <div className="notice error">{error}</div>}
      </section>

      <section className="panel">
        <h2>Resumo</h2>
        <div className="pipeline-stats">
          <div className="stat-card">
            <span className="stat-label">Vídeos em processamento</span>
            <strong>{status?.active_videos ?? 0}</strong>
          </div>
          <div className="stat-card">
            <span className="stat-label">Prontos p/ YouTube</span>
            <strong>{status?.ready_for_upload ?? 0}</strong>
          </div>
          <div className="stat-card">
            <span className="stat-label">Enviados ao YouTube</span>
            <strong>{status?.uploaded_youtube ?? 0}</strong>
          </div>
          <div className="stat-card">
            <span className="stat-label">Jobs na fila</span>
            <strong>{queueTotal}</strong>
          </div>
        </div>
      </section>

      {status && (
        <section className="panel">
          <h2>Filas</h2>
          <div className="queue-grid">
            {Object.entries(status.queues).map(([name, count]) => (
              <div className="queue-item" key={name}>
                <span>{name}</span>
                <strong>{count}</strong>
              </div>
            ))}
          </div>
        </section>
      )}

      <YouTubeUploadActivityPanel />

      <p className="pipeline-hint">
        {running
          ? "Automação ativa: o watcher escaneia a pasta input a cada poucos segundos. Use Escanear input para forçar agora."
          : "Automação pausada: nenhum vídeo novo será detectado até clicar em Iniciar automação."}
        {" "}
        Pausar adia jobs enfileirados; jobs já em execução podem terminar a etapa atual.
      </p>
    </div>
  );
}

function YouTubeUploadActivityPanel() {
  const [activity, setActivity] = useState<YouTubeUploadActivity | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [actionLoading, setActionLoading] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await fetch(`${API_URL}/youtube/upload-activity?limit=50`);
      if (!res.ok) throw new Error(`Upload activity failed: ${res.status}`);
      setActivity((await res.json()) as YouTubeUploadActivity);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load YouTube activity");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = window.setInterval(load, 10000);
    return () => window.clearInterval(timer);
  }, [load]);

  async function startUploadQueue() {
    setActionLoading(true);
    setActionMsg(null);
    try {
      const res = await fetch(`${API_URL}/youtube/upload-pending`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(formatApiError((data as { detail?: unknown }).detail, "Upload queue failed"));
      }
      setActionMsg((data as { message?: string }).message ?? "Fila iniciada");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Upload queue failed");
    } finally {
      setActionLoading(false);
    }
  }

  const q = activity?.queue;

  return (
    <section className="panel youtube-upload-panel">
      <div className="panel-heading">
        <h2>YouTube — fila e tentativas</h2>
        <div className="toolbar-actions">
          <button onClick={load} disabled={loading}>Atualizar</button>
          <button onClick={startUploadQueue} disabled={actionLoading}>
            {actionLoading ? "…" : "Iniciar / retomar fila"}
          </button>
        </div>
      </div>

      {loading && !activity && <div className="empty">Carregando fila YouTube…</div>}
      {error && <div className="notice error">{error}</div>}
      {actionMsg && <div className="notice success">{actionMsg}</div>}

      {q && (
        <>
          <div className="pipeline-stats youtube-queue-stats">
            <div className="stat-card">
              <span className="stat-label">Na fila</span>
              <strong>{q.pending_count}</strong>
            </div>
            <div className="stat-card">
              <span className="stat-label">Enviados</span>
              <strong>{q.uploaded_count}</strong>
            </div>
            <div className="stat-card">
              <span className="stat-label">Job ativo</span>
              <strong>{q.queue_running > 0 ? "sim" : q.queue_scheduled > 0 ? "agendado" : "não"}</strong>
            </div>
            <div className="stat-card">
              <span className="stat-label">Modo</span>
              <strong>{q.catchup_mode ? "catch-up" : "normal"}</strong>
            </div>
          </div>

          <p className="pipeline-hint">
            Após upload com sucesso: aguarda {formatDuration(q.success_cooldown_seconds ?? q.interval_short_seconds)}.
            Se o YouTube bloquear: nova tentativa a cada {formatDuration(q.attempt_interval_seconds ?? q.limit_retry_seconds)}.
            Backlog grande <strong>não acelera</strong> os envios.
            {q.next_upload_at && <> Próxima tentativa prevista: <strong>{q.next_upload_at}</strong>.</>}
            {q.limit_backoff_seconds > 0 && (
              <> Limite YouTube — retoma em {formatDuration(q.limit_backoff_seconds)}.</>
            )}
            {q.active_render_output_id != null && q.queue_running + q.queue_scheduled + q.queue_waiting > 0 && (
              <> Job ativo: output #{q.active_render_output_id}.</>
            )}
            {" "}
            A fila de upload roda <strong>independente</strong> da automação (pausada ou não).
          </p>

          <h3 className="subsection-title">Tentativas recentes</h3>
          {!activity?.items.length ? (
            <div className="empty">Nenhuma tentativa de upload registrada ainda.</div>
          ) : (
            <div className="youtube-upload-table-wrap">
              <table className="youtube-upload-table">
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Tipo</th>
                    <th>Status</th>
                    <th>Título</th>
                    <th>Atualizado</th>
                    <th>Link / erro</th>
                  </tr>
                </thead>
                <tbody>
                  {activity.items.map((item) => (
                    <tr key={item.id} className={`yt-row yt-row-${item.status.toLowerCase()}`}>
                      <td>{item.id}</td>
                      <td>{item.output_type === "SHORT" ? "Short" : "Completo"}</td>
                      <td>
                        <span className={`badge yt-status-${item.status.toLowerCase()}`}>
                          {item.status}
                        </span>
                      </td>
                      <td className="yt-title">{item.title ?? "—"}</td>
                      <td className="yt-date">{formatDateTime(item.updated_at)}</td>
                      <td className="yt-detail">
                        {item.youtube_url ? (
                          <a href={item.youtube_url} target="_blank" rel="noreferrer">
                            {item.youtube_video_id ?? "YouTube"}
                          </a>
                        ) : item.error_message ? (
                          <span className="yt-error" title={item.error_message}>
                            {item.error_message.length > 80
                              ? `${item.error_message.slice(0, 80)}…`
                              : item.error_message}
                          </span>
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <h3 className="subsection-title">Logs</h3>
          {!activity?.logs.length ? (
            <div className="empty">Sem logs de upload.</div>
          ) : (
            <ul className="youtube-log-list">
              {activity.logs.map((log, index) => (
                <li key={`${log.render_output_id}-${log.at}-${index}`} className={`yt-log yt-log-${log.level}`}>
                  <span className="yt-log-time">{formatDateTime(log.at)}</span>
                  <span className={`yt-log-level yt-log-level-${log.level}`}>{log.level}</span>
                  <span className="yt-log-msg">{log.message}</span>
                </li>
              ))}
            </ul>
          )}

          <details className="youtube-tips">
            <summary>Como aumentar quantos vídeos o YouTube aceita?</summary>
            <ul>
              <li><strong>Draft mode ON</strong> → upload como <strong>unlisted</strong> (não privado; não listado no canal).</li>
              <li>A API do YouTube não tem status &quot;draft&quot; — unlisted é o equivalente mais próximo.</li>
              <li><strong>Limite diário</strong> (<code>uploadLimitExceeded</code>) vale para unlisted, private e public.</li>
              <li><strong>Verificar o canal</strong> no YouTube Studio (telefone) — libera mais uploads/dia.</li>
              <li>Após upload com sucesso: aguarda <strong>2 horas</strong> (7200 s) antes da próxima tentativa.</li>
              <li>Se o YouTube bloquear: nova tentativa a cada <strong>10 min</strong> (600 s).</li>
              <li>Backlog grande <strong>não acelera</strong> — evita burst de uploads.</li>
            </ul>
          </details>
        </>
      )}
    </section>
  );
}

function SettingsPage(props: {
  loading: boolean;
  settings: Record<string, Setting>;
  drafts: Record<string, string>;
  settingList: Setting[];
  message: string | null;
  error: string | null;
  pathResults: Record<string, PathCheck> | null;
  onDraftChange: (key: string, value: string) => void;
  onSave: (key: string) => void;
  onRefresh: () => void;
  onTestPaths: () => void;
  onOpenCleanup: () => void;
  onOpenReset: () => void;
}) {
  if (props.loading) {
    return <div className="empty">Loading settings...</div>;
  }

  return (
    <div className="settings">
      <div className="toolbar">
        <div>{props.settingList.length} operational settings</div>
        <div className="toolbar-actions">
          <button onClick={props.onRefresh}>Refresh</button>
          <button onClick={props.onOpenCleanup}>Limpar arquivos temporários</button>
          <button className="btn-danger" onClick={props.onOpenReset}>Reset videos and outputs</button>
        </div>
      </div>
      {props.message && <div className="notice success">{props.message}</div>}
      {props.error && <div className="notice error">{props.error}</div>}
      {sections.map((section) => (
        <section className="panel" key={section.title}>
          <div className="panel-heading">
            <h2>{section.title}</h2>
            {section.title === "Paths" && <button onClick={props.onTestPaths}>Test paths</button>}
          </div>
          <div className="field-grid">
            {section.keys.map(([key, label]) => (
              <SettingField
                key={key}
                label={label}
                setting={props.settings[key]}
                value={props.drafts[key] ?? ""}
                onChange={(value) => props.onDraftChange(key, value)}
                onSave={() => props.onSave(key)}
              />
            ))}
          </div>
          {"youtubePanel" in section && section.youtubePanel && (
            <YouTubeSetupPanel onRefresh={props.onRefresh} />
          )}
          {"actions" in section && (
            <div className="action-row">
              {section.actions.map((action) => (
                <button key={action} disabled>
                  {action} placeholder
                </button>
              ))}
            </div>
          )}
          {section.title === "Paths" && props.pathResults && <PathResults results={props.pathResults} />}
        </section>
      ))}
    </div>
  );
}

function YouTubeSetupPanel({ onRefresh }: { onRefresh: () => void }) {
  const [status, setStatus] = useState<YouTubeStatus | null>(null);
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadStatus = useCallback(async () => {
    try {
      const res = await fetch(`${API_URL}/youtube/status`);
      if (!res.ok) throw new Error(`Status failed: ${res.status}`);
      setStatus((await res.json()) as YouTubeStatus);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load YouTube status");
    }
  }, []);

  useEffect(() => {
    loadStatus();
  }, [loadStatus]);

  async function saveCredentials() {
    setLoading(true);
    setMessage(null);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/youtube/credentials`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ client_id: clientId, client_secret: clientSecret }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error((data as { detail?: string }).detail ?? "Save failed");
      setMessage("Credenciais OAuth salvas. Agora clique em Conectar YouTube.");
      setClientSecret("");
      await loadStatus();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save credentials");
    } finally {
      setLoading(false);
    }
  }

  async function connectYouTube() {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/youtube/auth-url`);
      const data = await res.json();
      if (!res.ok) throw new Error((data as { detail?: string }).detail ?? "Auth URL failed");
      window.open((data as { auth_url: string }).auth_url, "_blank", "noopener,noreferrer");
      setMessage("Abra a aba do Google, autorize e volte aqui para testar a conexão.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start OAuth");
    } finally {
      setLoading(false);
    }
  }

  async function testConnection() {
    setLoading(true);
    setMessage(null);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/youtube/test-connection`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error((data as { detail?: string }).detail ?? "Test failed");
      setMessage(`Conexão OK — canal: ${(data as { channel_title?: string }).channel_title ?? "conectado"}`);
      await loadStatus();
      onRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Connection test failed");
    } finally {
      setLoading(false);
    }
  }

  async function disconnectYouTube() {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/youtube/disconnect`, { method: "POST" });
      if (!res.ok) throw new Error(`Disconnect failed: ${res.status}`);
      setMessage("Token YouTube removido.");
      await loadStatus();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Disconnect failed");
    } finally {
      setLoading(false);
    }
  }

  async function enableAutoUpload() {
    setLoading(true);
    setMessage(null);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/youtube/enable-upload?enabled=true`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error((data as { detail?: string }).detail ?? "Enable failed");
      setMessage("Upload automático ATIVADO. Novos vídeos serão enviados ao YouTube após metadata.");
      await loadStatus();
      onRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Enable upload failed");
    } finally {
      setLoading(false);
    }
  }

  async function uploadPending(limit = 0) {
    setLoading(true);
    setMessage(null);
    setError(null);
    try {
      const url =
        limit > 0
          ? `${API_URL}/youtube/upload-pending?limit=${limit}`
          : `${API_URL}/youtube/upload-pending`;
      const res = await fetch(url, { method: "POST" });
      const data = (await res.json()) as {
        detail?: string;
        queued?: number;
        message?: string;
        render_output_ids?: number[];
      };
      if (!res.ok) throw new Error(data.detail ?? "Upload pending failed");
      setMessage(
        `${data.message ?? "OK"} — IDs: ${(data.render_output_ids ?? []).slice(0, 10).join(", ")}` +
          ((data.render_output_ids?.length ?? 0) > 10 ? "…" : "")
      );
      await loadStatus();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Upload pending failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="youtube-panel">
      <div className="youtube-steps">
        <p><strong>Passo 1.</strong> No Google Cloud Console, crie um projeto e ative a YouTube Data API v3.</p>
        <p><strong>Passo 2.</strong> Crie credenciais OAuth (tipo Web) com redirect:</p>
        <code>{status?.redirect_uri ?? "http://localhost:8000/youtube/oauth/callback"}</code>
        <p><strong>Passo 3.</strong> Cole Client ID e Client Secret abaixo e salve.</p>
        <p><strong>Passo 4.</strong> Conecte a conta, ative upload automático e salve a setting <code>AETHEL_YOUTUBE_ENABLED</code>.</p>
        <p><strong>Escopos necessários:</strong> upload de vídeos + leitura do canal (readonly).</p>
        <details className="youtube-tips">
          <summary>Trocar para conta real (localhost continua OK)</summary>
          <ol>
            <li>No Google Cloud Console, mantenha o redirect <code>http://localhost:8000/youtube/oauth/callback</code> nas credenciais OAuth (tipo Web).</li>
            <li>Clique em <strong>Desconectar</strong> abaixo — remove o token da conta de teste.</li>
            <li>Clique em <strong>Conectar YouTube</strong> e faça login com a conta real do canal.</li>
            <li>Clique em <strong>Testar conexão</strong> — deve mostrar o nome do canal correto.</li>
            <li>No YouTube Studio, verifique o canal (telefone) para aumentar o limite diário de uploads.</li>
          </ol>
        </details>
      </div>
      {status && (
        <div className="youtube-status">
          <span className={status.connected ? "badge badge-ok" : "badge badge-neutral"}>
            {status.connected ? `Conectado: ${status.channel_title ?? "canal"}` : "Não conectado"}
          </span>
          <span className="badge badge-neutral">
            Credenciais: {status.client_secrets_present ? "OK" : "pendente"}
          </span>
          <span className="badge badge-neutral">
            Token: {status.token_present ? "OK" : "pendente"}
          </span>
        </div>
      )}
      <div className="field-grid">
        <label className="field">
          <span>Google Client ID</span>
          <input type="text" value={clientId} onChange={(e) => setClientId(e.target.value)} disabled={loading} />
        </label>
        <label className="field">
          <span>Google Client Secret</span>
          <input type="password" value={clientSecret} onChange={(e) => setClientSecret(e.target.value)} disabled={loading} />
        </label>
      </div>
      <div className="action-row">
        <button onClick={saveCredentials} disabled={loading || !clientId || !clientSecret}>
          Salvar credenciais OAuth
        </button>
        <button onClick={connectYouTube} disabled={loading || !status?.client_secrets_present}>
          Conectar YouTube
        </button>
        <button onClick={testConnection} disabled={loading}>Testar conexão</button>
        <button onClick={disconnectYouTube} disabled={loading || !status?.token_present}>
          Desconectar
        </button>
        <button onClick={loadStatus} disabled={loading}>Atualizar status</button>
      </div>
      <p className="pipeline-hint">
        Upload automático: 1 vídeo por vez. Após sucesso, pausa <strong>2 horas</strong> (7200 s).
        Se o YouTube bloquear, tenta de novo a cada <strong>10 min</strong> (600 s).
        Com <strong>Draft mode</strong> ativo, envia como <strong>unlisted</strong> (não privado, não aparece no canal).
      </p>
      <div className="action-row">
        <button onClick={enableAutoUpload} disabled={loading || !status?.connected}>
          Ativar upload automático
        </button>
        <button onClick={() => uploadPending(0)} disabled={loading || !status?.connected}>
          Iniciar fila de upload
        </button>
      </div>
      {message && <div className="notice success">{message}</div>}
      {error && <div className="notice error">{error}</div>}
      {status?.connection_error && <div className="notice error">{status.connection_error}</div>}
    </div>
  );
}

function SettingField(props: {
  label: string;
  setting: Setting | undefined;
  value: string;
  onChange: (value: string) => void;
  onSave: () => void;
}) {
  if (!props.setting) {
    return null;
  }

  const isBoolean = props.setting.value_type === "boolean";
  const inputType = props.setting.value_type === "integer" || props.setting.value_type === "float" ? "number" : "text";

  return (
    <label className="field">
      <span>{props.label}</span>
      <div className="field-control">
        {isBoolean ? (
          <input
            type="checkbox"
            checked={props.value === "true"}
            onChange={(event) => props.onChange(event.currentTarget.checked ? "true" : "false")}
          />
        ) : (
          <input type={inputType} value={props.value} onChange={(event) => props.onChange(event.currentTarget.value)} />
        )}
        <button onClick={props.onSave}>Save</button>
      </div>
    </label>
  );
}

function PathResults({ results }: { results: Record<string, PathCheck> }) {
  return (
    <div className="path-results">
      {Object.entries(results).map(([key, result]) => (
        <div className={result.ok ? "path-result ok" : "path-result bad"} key={key}>
          <strong>{key}</strong>
          <span>{result.path}</span>
          <span>{result.ok ? "ok" : result.error || "failed"}</span>
        </div>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Workdir cleanup modal
// ---------------------------------------------------------------------------

function CleanupWorkdirModal({ onClose }: { onClose: () => void }) {
  const [mode, setMode] = useState<CleanupMode>("success_only");
  const [olderThanHours, setOlderThanHours] = useState(24);
  const [confirmText, setConfirmText] = useState("");
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [cleanupError, setCleanupError] = useState<string | null>(null);

  const canConfirm = confirmText === "CLEAN_WORKDIR" && !loading;

  async function doCleanup() {
    if (!canConfirm) return;
    setLoading(true);
    setCleanupError(null);
    setResult(null);
    try {
      const response = await fetch(`${API_URL}/admin/cleanup-workdir`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode,
          older_than_hours: olderThanHours,
          confirmation: "CLEAN_WORKDIR",
        }),
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(formatApiError((data as { detail?: unknown }).detail, `Cleanup failed with ${response.status}`));
      }
      const d = data as CleanupWorkdirResponse;
      setResult(
        `Cleanup concluido - arquivos removidos: ${d.files_deleted}, ` +
        `pastas removidas: ${d.dirs_deleted}, ` +
        `liberado: ${formatBytes(d.bytes_freed)}, ` +
        `arquivos mantidos: ${d.files_kept}.`
      );
    } catch (err) {
      setCleanupError(err instanceof Error ? err.message : "Cleanup failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2 className="modal-title neutral">Limpar arquivos temporários</h2>
        <p className="modal-warning neutral">
          Remove somente conteudo dentro do Workdir. Não altera o banco nem a aba Videos.
          Outputs, input, assets, processed e failed ficam fora desta limpeza.
        </p>
        <div className="reset-options">
          {(
            [
              ["success_only", "Somente videos finalizados com sucesso"],
              ["older_than", "Arquivos mais antigos que o limite"],
              ["all", "Todo o Workdir"],
            ] as [CleanupMode, string][]
          ).map(([value, label]) => (
            <label key={value} className="reset-option">
              <input
                type="radio"
                checked={mode === value}
                onChange={() => setMode(value)}
                disabled={loading}
              />
              <span>{label}</span>
            </label>
          ))}
        </div>
        <label className="field">
          <span>Older than hours</span>
          <input
            type="number"
            min={1}
            value={olderThanHours}
            onChange={(e) => setOlderThanHours(Number.parseInt(e.target.value || "24", 10))}
            disabled={loading || mode !== "older_than"}
          />
        </label>
        <div className="confirm-input-wrap">
          <label>Digite <strong>CLEAN_WORKDIR</strong> para confirmar:</label>
          <input
            className="confirm-input"
            type="text"
            value={confirmText}
            onChange={(e) => setConfirmText(e.target.value)}
            placeholder="CLEAN_WORKDIR"
            disabled={loading}
          />
        </div>
        {result && <div className="notice success">{result}</div>}
        {cleanupError && <div className="notice error">{cleanupError}</div>}
        <div className="modal-actions">
          <button onClick={onClose} disabled={loading}>Cancelar</button>
          <button onClick={doCleanup} disabled={!canConfirm}>
            {loading ? "Limpando..." : "Limpar workdir"}
          </button>
        </div>
      </div>
    </div>
  );
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const mb = bytes / 1024 / 1024;
  if (mb < 1024) return `${mb.toFixed(1)} MB`;
  return `${(mb / 1024).toFixed(2)} GB`;
}

// ---------------------------------------------------------------------------
// Reset modal
// ---------------------------------------------------------------------------

function ResetModal({ onClose }: { onClose: () => void }) {
  const [opts, setOpts] = useState<ResetOptions>({
    clear_database: true,
    reset_sequences: true,
    clear_redis: true,
    clear_shorts: true,
    clear_completos: true,
    clear_workdir: true,
    clear_processed: true,
    clear_failed: false,
    move_processed_back_to_input: true,
  });
  const [confirmText, setConfirmText] = useState("");
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [resetError, setResetError] = useState<string | null>(null);

  const canConfirm = confirmText === "RESET" && !loading;

  function toggleOpt(key: keyof ResetOptions) {
    setOpts((o) => ({ ...o, [key]: !o[key] }));
  }

  async function doReset() {
    if (!canConfirm) return;
    setLoading(true);
    setResetError(null);
    setResult(null);
    try {
      const response = await fetch(`${API_URL}/admin/reset-processing-state`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...opts, confirmation: "RESET" }),
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(formatApiError((data as { detail?: unknown }).detail, `Reset failed with ${response.status}`));
      }
      const d = data as {
        tables_cleared: { videos: number; render_outputs: number; video_artifacts: number };
        sequences_reset: boolean;
        redis_cleared: boolean;
        files_deleted: { shorts: number; completos: number; workdir: number; processed: number; failed: number };
        processed_moved_back_to_input: number;
      };
      setResult(
        `Reset concluído — ` +
        `videos: ${d.tables_cleared.videos}, ` +
        `render_outputs: ${d.tables_cleared.render_outputs}, ` +
        `video_artifacts: ${d.tables_cleared.video_artifacts}. ` +
        `Sequences resetadas: ${d.sequences_reset ? "sim" : "não"}. ` +
        `Redis limpo: ${d.redis_cleared ? "sim" : "não"}. ` +
        `Arquivos removidos — shorts: ${d.files_deleted.shorts}, ` +
        `completos: ${d.files_deleted.completos}, workdir: ${d.files_deleted.workdir}, ` +
        `processed: ${d.files_deleted.processed}` +
        (d.processed_moved_back_to_input > 0
          ? `. Movidos de volta ao input: ${d.processed_moved_back_to_input}.`
          : ".")
      );
    } catch (err) {
      setResetError(err instanceof Error ? err.message : "Reset failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2 className="modal-title">⚠ Reset videos e outputs</h2>
        <p className="modal-warning">
          <strong>Arquivos e banco são coisas separadas.</strong> Apagar pastas (Shorts, Completos, Workdir)
          remove os vídeos do disco, mas a aba <strong>Videos</strong> continua mostrando IDs e títulos
          enquanto existirem registros no banco.
          Para limpar a lista da dashboard, mantenha marcado{" "}
          <strong>Deletar todos os registros do banco</strong>.
          Com &quot;Resetar IDs/sequências&quot; marcado, os contadores voltam para 1.
          <strong> Não pode ser desfeita.</strong>
        </p>
        <div className="reset-options">
          {(
            [
              ["clear_database", "Deletar registros do banco (limpa a aba Videos — obrigatório p/ sumir IDs/nomes)"],
              ["reset_sequences", "Resetar IDs/sequências do banco (recomendado)"],
              ["clear_redis", "Limpar filas do Redis"],
              ["clear_shorts", "Deletar arquivos na pasta Shorts"],
              ["clear_completos", "Deletar arquivos na pasta Completos"],
              ["clear_workdir", "Deletar arquivos no Workdir (análise/renders)"],
              ["clear_processed", "Deletar arquivos na pasta Processados"],
              ["clear_failed", "Deletar arquivos na pasta Failed"],
              ["move_processed_back_to_input", "Mover processados de volta ao input (reprocessar)"],
            ] as [keyof ResetOptions, string][]
          ).map(([key, label]) => (
            <label key={key} className="reset-option">
              <input
                type="checkbox"
                checked={opts[key]}
                onChange={() => toggleOpt(key)}
                disabled={loading}
              />
              <span>{label}</span>
            </label>
          ))}
        </div>
        <div className="confirm-input-wrap">
          <label>Digite <strong>RESET</strong> para confirmar:</label>
          <input
            className="confirm-input"
            type="text"
            value={confirmText}
            onChange={(e) => setConfirmText(e.target.value)}
            placeholder="RESET"
            disabled={loading}
          />
        </div>
        {result && <div className="notice success">{result}</div>}
        {resetError && <div className="notice error">{resetError}</div>}
        <div className="modal-actions">
          <button onClick={onClose} disabled={loading}>Cancelar</button>
          <button className="btn-danger" onClick={doReset} disabled={!canConfirm} title={!canConfirm ? 'Digite RESET no campo abaixo para habilitar' : undefined}>
            {loading ? "Resetando…" : "Confirmar reset"}
          </button>
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Videos page
// ---------------------------------------------------------------------------

type VideosSubPage = "home" | "shorts" | "completos";

function VideosPage() {
  const [sub, setSub] = useState<VideosSubPage>("home");
  if (sub === "shorts") return <VideosListPage type="SHORT" label="Shorts" onBack={() => setSub("home")} />;
  if (sub === "completos") return <VideosListPage type="LONG_SUMMARY" label="Completos" onBack={() => setSub("home")} />;
  return (
    <div className="videos-home">
      <p className="videos-subtitle">Selecione o tipo de vídeo para ver a prévia de publicação.</p>
      <div className="video-type-cards">
        <button className="video-type-card" onClick={() => setSub("shorts")}>
          <div className="card-icon">📱</div>
          <div className="card-title">Shorts</div>
          <div className="card-desc">Vídeos curtos 9:16 para TikTok / Reels / Shorts</div>
        </button>
        <button className="video-type-card" onClick={() => setSub("completos")}>
          <div className="card-icon">🎬</div>
          <div className="card-title">Completos</div>
          <div className="card-desc">Resumos completos 16:9 para YouTube</div>
        </button>
      </div>
    </div>
  );
}

function VideosListPage({
  type,
  label,
  onBack,
}: {
  type: "SHORT" | "LONG_SUMMARY";
  label: string;
  onBack: () => void;
}) {
  const [items, setItems] = useState<RenderOutput[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const pageSize = 12;

  const load = useCallback(
    async (p: number) => {
      setLoading(true);
      setListError(null);
      try {
        const params = new URLSearchParams({
          output_type: type,
          page: String(p),
          page_size: String(pageSize),
        });
        const res = await fetch(`${API_URL}/outputs?${params}`);
        if (!res.ok) throw new Error(`GET /outputs failed with ${res.status}`);
        const data = (await res.json()) as RenderOutputList;
        setItems(data.items);
        setTotal(data.total);
        setPage(p);
      } catch (err) {
        setListError(err instanceof Error ? err.message : "Failed to load outputs");
      } finally {
        setLoading(false);
      }
    },
    [type]
  );

  useEffect(() => {
    load(1);
  }, [load]);

  const totalPages = Math.ceil(total / pageSize);

  return (
    <div className="videos-list">
      <div className="videos-list-header">
        <button className="btn-back" onClick={onBack}>← Voltar</button>
        <h2>{label}</h2>
        <span className="total-badge">{total} outputs</span>
      </div>
      {loading && <div className="empty">Carregando…</div>}
      {listError && <div className="notice error">{listError}</div>}
      {!loading && items.length === 0 && (
        <div className="empty">
          <p>Nenhum output de {label.toLowerCase()} ainda.</p>
          <p>Processe um vídeo pelo pipeline e volte aqui.</p>
        </div>
      )}
      <div className="output-grid">
        {items.map((item) => (
          <OutputCard key={item.id} output={item} />
        ))}
      </div>
      {totalPages > 1 && (
        <div className="pagination">
          <button disabled={page <= 1} onClick={() => load(page - 1)}>← Prev</button>
          <span>Página {page} de {totalPages}</span>
          <button disabled={page >= totalPages} onClick={() => load(page + 1)}>Next →</button>
        </div>
      )}
    </div>
  );
}

function OutputCard({ output }: { output: RenderOutput }) {
  const [expanded, setExpanded] = useState(false);

  const statusClass = output.status.includes("FAIL")
    ? "badge badge-fail"
    : output.status.includes("READY") || output.status.includes("UPLOAD") || output.status === "COMPLETE"
      ? "badge badge-ok"
      : "badge badge-neutral";

  const pubStatusLabel =
    PUBLICATION_STATUS_LABELS[output.publication_status ?? ""] ??
    output.publication_status ??
    "Not ready";

  const filename = output.output_path ? output.output_path.split(/[\/\\]/).pop() : null;
  const duration =
    output.duration_seconds != null
      ? `${Math.floor(output.duration_seconds / 60)}m${Math.floor(output.duration_seconds % 60)}s`
      : null;
  const createdDate = new Date(output.created_at).toLocaleString("pt-BR");

  return (
    <div className="output-card">
      {output.thumbnail_path && (
        <div className="output-thumb">
          <img src={`${API_URL}/outputs/${output.id}/thumbnail-image`} alt="thumbnail" />
        </div>
      )}
      <div className="output-card-body">
        <div className="output-card-top">
          <span className={statusClass}>{output.status}</span>
          <span className="badge badge-type">{output.output_type === "SHORT" ? "Short" : "Completo"}</span>
        </div>
        <h3 className="output-title">{output.title ?? <em>Sem título</em>}</h3>
        {output.description && (
          <p className="output-description">
            {expanded
              ? output.description
              : output.description.slice(0, 120) + (output.description.length > 120 ? "…" : "")}
            {output.description.length > 120 && (
              <button className="btn-link" onClick={() => setExpanded(!expanded)}>
                {expanded ? " menos" : " mais"}
              </button>
            )}
          </p>
        )}
        {output.hashtags_json && output.hashtags_json.length > 0 && (
          <div className="output-hashtags">
            {output.hashtags_json.map((h) => (
              <span key={h} className="hashtag">{h}</span>
            ))}
          </div>
        )}
        <div className="output-meta">
          {filename && <span title={output.output_path ?? ""}>{filename}</span>}
          {output.resolution && <span>{output.resolution}</span>}
          {duration && <span>⏱ {duration}</span>}
          <span title="Publication status">📢 {pubStatusLabel}</span>
          {output.youtube_url && (
            <a href={output.youtube_url} target="_blank" rel="noreferrer" className="btn-link">
              YouTube
            </a>
          )}
          <span>{createdDate}</span>
        </div>
      </div>
    </div>
  );
}

function coerceDraftValue(value: string, valueType: string): string | number | boolean {
  if (valueType === "boolean") {
    return value === "true";
  }
  if (valueType === "integer") {
    return Number.parseInt(value || "0", 10);
  }
  if (valueType === "float") {
    return Number.parseFloat(value || "0");
  }
  return value;
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
