import { useEffect, useMemo, useState } from "react";
import { cancelJob, createJob, deleteJob, pauseJob, resumeJob } from "../api";
import type { Model } from "../api";
import { useApp } from "../store";
import { Icon } from "../icons";
import { Modal } from "../components/Modal";
import { StatusBadge } from "../components/StatusBadge";
import { formatDate, sourceIcon } from "../storage";
import { V2_LANGUAGE_NAMES } from "../i18n";

const ACTIVE_STATUSES = ["queued", "preparing", "loading_model", "transcribing", "paused"];

function LiveProgressCell({ sessionId, initialProgress, initialStatus }: {
  sessionId: string;
  initialProgress: number;
  initialStatus: string;
}) {
  const [progress, setProgress] = useState(initialProgress);
  const [status, setStatus] = useState(initialStatus);
  const { t, patchSession } = useApp();

  useEffect(() => {
    if (!ACTIVE_STATUSES.includes(initialStatus)) return;

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;

    async function poll() {
      try {
        const response = await fetch(`/api/transcriptions/${encodeURIComponent(sessionId)}`);
        if (!response.ok) return;
        const job = await response.json();
        if (cancelled) return;
        setProgress(job.progress || 0);
        setStatus(job.status);
        patchSession(sessionId, { progress: job.progress, status: job.status });
        if (ACTIVE_STATUSES.includes(job.status)) {
          timer = setTimeout(poll, 1000);
        }
      } catch {
        if (!cancelled) timer = setTimeout(poll, 2000);
      }
    }

    timer = setTimeout(poll, 1000);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [sessionId, initialStatus, patchSession]);

  if (!ACTIVE_STATUSES.includes(status) || !ACTIVE_STATUSES.includes(initialStatus)) return null;

  const pct = Math.round(progress * 100);
  return (
    <div className="live-progress-cell" aria-label={t("history.progress")}>
      <div className="live-progress-bar">
        <div className="live-progress-fill" style={{ width: `${pct}%` }} />
      </div>
      <span className="live-progress-pct">{pct}%</span>
    </div>
  );
}

export function HistoryView() {
  const { t, lang, sessions, removeSessions, navigate, patchSession, setError } = useApp();
  const [query, setQuery] = useState("");
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [renameTarget, setRenameTarget] = useState<{ id: string; value: string } | null>(null);
  const [retryingId, setRetryingId] = useState<string | null>(null);
  const [retryConfirm, setRetryConfirm] = useState<{ id: string; model: string; language: string; filename: string | null } | null>(null);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return sessions;
    return sessions.filter((s) =>
      (s.displayName ?? "").toLowerCase().includes(q) ||
      (s.transcriptPreview ?? "").toLowerCase().includes(q) ||
      (s.originalFilename ?? "").toLowerCase().includes(q)
    );
  }, [sessions, query]);

  function toggleSelect(id: string) {
    setSelected((prev) => { const next = new Set(prev); next.has(id) ? next.delete(id) : next.add(id); return next; });
  }
  function selectAll() { setSelected(new Set(filtered.map((s) => s.id))); }
  function clearSelect() { setSelected(new Set()); }
  function exitSelect() { setSelectMode(false); clearSelect(); }

  async function handlePause(id: string) {
    try {
      const updated = await pauseJob(id);
      patchSession(id, { status: updated.status });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("error.cancel"));
    }
  }

  async function handleResume(id: string) {
    try {
      const updated = await resumeJob(id);
      patchSession(id, { status: updated.status });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("error.cancel"));
    }
  }

  async function handleRetry(id: string, model: string, language: string, filename: string | null) {
    if (retryingId) return;
    setRetryingId(id);
    try {
      const response = await fetch(`/api/transcriptions/${encodeURIComponent(id)}/source`);
      if (!response.ok) throw new Error(t("history.retryFailed"));
      const blob = await response.blob();
      const file = new File([blob], filename || `retry-${id}.wav`, { type: blob.type || "audio/wav" });
      const newJob = await createJob(file, model as Model["id"], language, 0, 0);
      navigate("session", newJob.id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("error.create"));
    } finally {
      setRetryingId(null);
    }
  }

  async function deleteSelected() {
    const ids = Array.from(selected);
    await Promise.all(ids.map((id) => deleteJob(id).catch(() => undefined)));
    removeSessions(ids);
    exitSelect();
    setConfirmDelete(false);
  }

  async function deleteOne(id: string) {
    await deleteJob(id).catch(() => undefined);
    removeSessions([id]);
  }

  async function handleStop(id: string) {
    // Optimistically update status to cancelled
    patchSession(id, { status: "cancelled" });
    try {
      await cancelJob(id);
      // Status already updated optimistically
    } catch (_err) {
      // Revert optimistic update on error — best guess is "transcribing"
      patchSession(id, { status: "transcribing" });
    }
  }

  function startRename(id: string, current: string | null) {
    setRenameTarget({ id, value: current ?? "" });
  }
  function saveRename() {
    if (renameTarget) patchSession(renameTarget.id, { displayName: renameTarget.value.trim() || null });
    setRenameTarget(null);
  }

  return (
    <div className="content wide scroll">
      {/* Toolbar */}
      <section className="card pad mb-6">
        <div className="row-flex between gap-4" style={{ flexWrap: "wrap" }}>
          <div className="stack" style={{ gap: 2, flex: 1, minWidth: 220 }}>
            <span className="eyebrow">{sessions.length} {t("history.count")}</span>
            <h1 className="h1">{t("history.title")}</h1>
            <p className="faint" style={{ fontSize: 13 }}>{t("history.subtitle")}</p>
          </div>
          <div className="row-flex gap-2" style={{ flexWrap: "wrap" }}>
            <div className="row-flex gap-2" style={{ background: "rgba(0,0,0,0.25)", border: "1px solid rgba(255,255,255,0.06)", borderRadius: "var(--r-sm)", padding: "0 12px" }}>
              <Icon name="search" size={18} />
              <input className="input" style={{ background: "transparent", border: "none", padding: "10px 0", minWidth: 180 }} placeholder={t("history.search")} value={query} onChange={(e) => setQuery(e.target.value)} />
            </div>
            {!selectMode ? (
              <button className="btn btn-ghost" onClick={() => { setSelectMode(true); }}><Icon name="check_circle" size={18} />{t("history.select")}</button>
            ) : (
              <>
                <button className="btn btn-ghost sm" onClick={selectAll}><Icon name="done_all" size={16} />{t("history.selectAll")}</button>
                <button className="btn btn-danger sm" disabled={selected.size === 0} onClick={() => setConfirmDelete(true)}><Icon name="delete" size={16} />{t("history.deleteSelected")} ({selected.size})</button>
                <button className="btn btn-ghost sm" onClick={exitSelect}>{t("history.exitSelect")}</button>
              </>
            )}
          </div>
        </div>
      </section>

      {/* List */}
      {filtered.length === 0 ? (
        <div className="empty">
          <Icon name="history" size={48} />
          <h2 className="h2">{query ? t("history.empty") : t("history.empty")}</h2>
          <p className="faint">{t("history.emptyHint")}</p>
          <button className="btn btn-gold mt-2" onClick={() => navigate("home")}>{t("session.new")}</button>
        </div>
      ) : (
        <div className="list">
          {filtered.map((s) => {
            const isSelected = selected.has(s.id);
            const defaultName = `${t("nav.session")} ${s.id.slice(-4)}`;
            return (
              <div key={s.id} className={`row ${isSelected ? "selected" : ""}`} onClick={() => selectMode ? toggleSelect(s.id) : navigate("session", s.id)}>
                {selectMode ? (
                  <span className="row-icon" style={{ background: isSelected ? "rgba(230,202,101,0.2)" : "rgba(255,255,255,0.04)" }}>
                    <Icon name={isSelected ? "check_circle" : "radio_button_unchecked"} size={20} fill={isSelected} />
                  </span>
                ) : (
                  <span className="row-icon"><Icon name={sourceIcon(s.sourceType)} size={18} /></span>
                )}
                <div className="row-body">
                  <div className="row-title">{s.displayName ?? defaultName}</div>
                  <div className="row-preview">{s.transcriptPreview ?? s.originalFilename ?? "—"}</div>
                </div>
                <div className="row-meta">
                  <StatusBadge status={s.status} />
                  <span>{formatDate(s.createdAt, lang)}</span>
                  {s.durationMs ? <span>{Math.round(s.durationMs / 1000)}{t("common.sec")}</span> : null}
                  <LiveProgressCell
                    sessionId={s.id}
                    initialProgress={s.progress || 0}
                    initialStatus={s.status}
                  />
                </div>
                {!selectMode && (
                  <div className="row-actions">
                    {s.status === "transcribing" && (
                      <button className="icon-btn" style={{ width: 32, height: 32 }} onClick={(e) => { e.stopPropagation(); handlePause(s.id); }} title={t("home.pause")}>
                        <Icon name="pause" size={16} />
                      </button>
                    )}
                    {s.status === "paused" && (
                      <button className="icon-btn" style={{ width: 32, height: 32 }} onClick={(e) => { e.stopPropagation(); handleResume(s.id); }} title={t("home.resume")}>
                        <Icon name="play_arrow" size={16} />
                      </button>
                    )}
                    {["queued", "preparing", "loading_model", "transcribing"].includes(s.status) && (
                      <button className="icon-btn danger" style={{ width: 32, height: 32 }} onClick={(e) => { e.stopPropagation(); handleStop(s.id); }} title={t("history.stop")}>
                        <Icon name="stop" size={16} />
                      </button>
                    )}
                    {(s.status === "failed" || (s.status as string) === "interrupted") && (
                      <button
                        className="icon-btn"
                        style={{ width: 32, height: 32, opacity: retryingId === s.id ? 0.5 : 1 }}
                        disabled={retryingId === s.id}
                        onClick={(e) => { e.stopPropagation(); setRetryConfirm({ id: s.id, model: s.modelUsed, language: s.expectedLanguage, filename: s.originalFilename }); }}
                        title={t("history.retry")}
                      >
                        <Icon name="refresh" size={16} />
                      </button>
                    )}
                    <button className="icon-btn" style={{ width: 32, height: 32 }} onClick={(e) => { e.stopPropagation(); startRename(s.id, s.displayName); }} title={t("session.rename")}><Icon name="edit" size={16} /></button>
                    <button className="icon-btn danger" style={{ width: 32, height: 32 }} onClick={(e) => { e.stopPropagation(); deleteOne(s.id); }} title={t("session.delete")}><Icon name="delete" size={16} /></button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {confirmDelete && (
        <Modal title={t("history.deleteSelected")} danger confirmLabel={t("common.delete")} onClose={() => setConfirmDelete(false)} onConfirm={deleteSelected}>
          <p>{selected.size} {t("history.selected")}. {t("session.deleteConfirm")}</p>
        </Modal>
      )}

      {renameTarget && (
        <Modal title={t("session.rename")} confirmLabel={t("common.save")} onClose={() => setRenameTarget(null)} onConfirm={saveRename}>
          <input className="input" autoFocus value={renameTarget.value} onChange={(e) => setRenameTarget({ ...renameTarget, value: e.target.value })} onKeyDown={(e) => { if (e.key === "Enter") saveRename(); }} placeholder={t("session.name")} />
        </Modal>
      )}

      {retryConfirm && (
        <Modal
          title={t("history.retryConfirm")}
          confirmLabel={t("history.retry")}
          onClose={() => setRetryConfirm(null)}
          onConfirm={() => {
            const rc = retryConfirm;
            setRetryConfirm(null);
            if (rc) handleRetry(rc.id, rc.model, rc.language, rc.filename);
          }}
        >
          <p>{t("history.retryConfirmText")}</p>
          <div style={{ marginTop: "var(--sp-3)", padding: "var(--sp-3)", background: "var(--overlay-bg)", borderRadius: "var(--r-sm)", fontSize: 13 }}>
            <div><strong>{t("session.model")}:</strong> {retryConfirm.model.toUpperCase()}</div>
            <div><strong>{t("home.language")}:</strong> {["kazakh", "russian", "mixed", "auto"].includes(retryConfirm.language) ? t(`lang.${retryConfirm.language}`) : V2_LANGUAGE_NAMES.find((l) => l.id === retryConfirm.language)?.label ?? retryConfirm.language}</div>
            {retryConfirm.filename && <div><strong>{t("session.source")}:</strong> {retryConfirm.filename}</div>}
          </div>
        </Modal>
      )}
    </div>
  );
}
