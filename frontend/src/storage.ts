// ============================================================
// QazTriber — client-side session history (localStorage)
// Бэкенд не имеет эндпоинта списка задач, поэтому храним локально.
// ============================================================

import type { Job, ModelId, TranscriptionSegment, WordTimestamp } from "./api";

export type SourceType = "mic" | "file" | "dictaphone";
export type SessionStatus = Job["status"];

export interface SessionRecord {
  id: string;
  createdAt: number;
  sourceType: SourceType;
  originalFilename: string | null;
  durationMs: number | null;
  status: SessionStatus;
  transcriptPreview: string | null;
  transcript: string | null;
  modelUsed: ModelId;
  expectedLanguage: string;
  errorMessage: string | null;
  progress: number;
  stage: string;
  displayName: string | null;
}

const KEY = "qaztriber.sessions.v1";
const PREFS_KEY = "qaztriber.prefs.v1";

export interface Prefs {
  lang: "ru" | "kz";
  theme: "light" | "dark" | "system";
  defaultModel: ModelId;
  dictationEnabled: boolean;
  dictationHotkey: string;
  dictationTrigger: "hold" | "toggle";
  dictationInsertMode: "type" | "paste" | "clipboard";
}

const DEFAULT_PREFS: Prefs = {
  lang: "ru",
  theme: "dark",
  defaultModel: "220m",
  dictationEnabled: false,
  dictationHotkey: "alt+shift+KeyD",
  dictationTrigger: "hold",
  dictationInsertMode: "type",
};

function safeParse<T>(raw: string | null, fallback: T): T {
  if (!raw) return fallback;
  try { return JSON.parse(raw) as T; } catch { return fallback; }
}

export function loadSessions(): SessionRecord[] {
  if (typeof localStorage === "undefined") return [];
  return safeParse<SessionRecord[]>(localStorage.getItem(KEY), []);
}

function saveSessions(list: SessionRecord[]): void {
  if (typeof localStorage === "undefined") return;
  try { localStorage.setItem(KEY, JSON.stringify(list)); } catch { /* quota */ }
}

export function upsertSession(rec: SessionRecord): SessionRecord[] {
  const list = loadSessions();
  const idx = list.findIndex((s) => s.id === rec.id);
  if (idx >= 0) list[idx] = { ...list[idx], ...rec };
  else list.unshift(rec);
  saveSessions(list);
  return list;
}

export function patchSession(id: string, patch: Partial<SessionRecord>): SessionRecord[] {
  const list = loadSessions();
  const idx = list.findIndex((s) => s.id === id);
  if (idx >= 0) {
    list[idx] = { ...list[idx], ...patch };
    saveSessions(list);
  }
  return list;
}

export function removeSessions(ids: string[]): SessionRecord[] {
  const set = new Set(ids);
  const list = loadSessions().filter((s) => !set.has(s.id));
  saveSessions(list);
  return list;
}

export function clearSessions(): void {
  saveSessions([]);
}

export function renameSession(id: string, name: string | null): SessionRecord[] {
  return patchSession(id, { displayName: name && name.trim() ? name.trim() : null });
}

export function defaultDisplayName(index: number, lang: "ru" | "kz"): string {
  return lang === "kz" ? `Сессия ${index + 1}` : `Сессия ${index + 1}`;
}

export function loadPrefs(): Prefs {
  const prefs = { ...DEFAULT_PREFS, ...safeParse<Partial<Prefs>>(localStorage.getItem(PREFS_KEY), {}) };
  // Миграция: 600m удалён в v1.5.1 — несуществующая дефолтная модель → 220m.
  if (prefs.defaultModel !== "220m" && prefs.defaultModel !== "v2") {
    prefs.defaultModel = "220m";
  }
  return prefs;
}

export function savePrefs(prefs: Prefs): void {
  if (typeof localStorage === "undefined") return;
  try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch { /* quota */ }
}

export function formatTime(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  const h = Math.floor(whole / 3600);
  const m = Math.floor((whole % 3600) / 60);
  const s = whole % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function formatBytes(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(bytes > 1024 * 1024 * 1024 ? 1 : 0)} МБ`;
}

export function formatDate(ts: number, lang: "ru" | "kz"): string {
  const d = new Date(ts);
  const now = new Date();
  const isToday = d.toDateString() === now.toDateString();
  const yest = new Date(now); yest.setDate(now.getDate() - 1);
  const isYest = d.toDateString() === yest.toDateString();
  const time = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  const dateStr = d.toLocaleDateString(lang === "kz" ? "kk-KZ" : "ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" });
  if (isToday) return `${lang === "kz" ? "Бүгін" : "Сегодня"}, ${time}`;
  if (isYest) return `${lang === "kz" ? "Кеше" : "Вчера"}, ${time}`;
  return `${dateStr}, ${time}`;
}

export interface ServerSession {
  id: string;
  status: string;  // "completed" | "interrupted" | "failed" | "active"
  created_at: number;
  filename: string | null;
  model: string | null;
  expected_language: string | null;
  has_result: boolean;
  has_source: boolean;
  duration_seconds: number | null;
  error: string | null;
}

export async function syncSessionsFromServer(): Promise<SessionRecord[]> {
  try {
    const response = await fetch("http://127.0.0.1:8765/api/sessions");
    if (!response.ok) return loadSessions();
    const serverSessions: ServerSession[] = await response.json();

    const local = loadSessions();
    const localIds = new Set(local.map(s => s.id));

    // Add sessions from server that are not in localStorage
    for (const server of serverSessions) {
      if (!localIds.has(server.id)) {
        // New session from disk (recovery after restart)
        local.unshift({
          id: server.id,
          createdAt: server.created_at * 1000,  // convert to ms
          sourceType: "file",  // unknown, default to file
          originalFilename: server.filename,
          durationMs: server.duration_seconds ? server.duration_seconds * 1000 : null,
          status: server.status === "active" ? "queued" : server.status as SessionStatus,
          transcriptPreview: null,
          transcript: null,
          modelUsed: (server.model as ModelId) || "220m",
          expectedLanguage: server.expected_language || "mixed",
          errorMessage: server.error,
          progress: 0,
          stage: "",
          displayName: null,
        });
      }
    }

    saveSessions(local);
    return local;
  } catch {
    return loadSessions();  // fallback to localStorage
  }
}

export function sourceIcon(source: SourceType): string {
  switch (source) {
    case "mic": return "mic";
    case "file": return "description";
    case "dictaphone": return "graphic_eq";
  }
}

// ============================================================
// Субтитры (SRT/VTT) из сегментов v2 (VAD + пословные таймкоды)
// ============================================================

export interface SubtitleCue { start: number; end: number; text: string }

/** Разбивает сегменты на реплики: по концу предложения, максимум ~14 слов или ~7 секунд. */
export function buildSubtitleCues(segments: TranscriptionSegment[]): SubtitleCue[] {
  const cues: SubtitleCue[] = [];
  for (const seg of segments) {
    const words: WordTimestamp[] = seg.words ?? [];
    if (!words.length) {
      const clean = seg.text.trim();
      if (clean) cues.push({ start: seg.start, end: seg.end, text: clean });
      continue;
    }
    let buf: WordTimestamp[] = [];
    const flush = () => {
      if (!buf.length) return;
      const text = buf.map((w) => w.text.trim()).filter(Boolean).join(" ");
      if (text) cues.push({ start: buf[0].start, end: buf[buf.length - 1].end, text });
      buf = [];
    };
    for (const w of words) {
      buf.push(w);
      const sentenceEnd = /[.!?…。]$/.test(w.text);
      const tooLong = buf.length >= 14 || w.end - buf[0].start >= 7;
      if (sentenceEnd || tooLong) flush();
    }
    flush();
  }
  return cues;
}

function stamp(seconds: number, sep: "," | "."): string {
  const s = Math.max(0, seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = Math.floor(s % 60);
  const ms = Math.min(999, Math.round((s - Math.floor(s)) * 1000));
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}${sep}${String(ms).padStart(3, "0")}`;
}

export function segmentsToSrt(segments: TranscriptionSegment[]): string {
  return buildSubtitleCues(segments)
    .map((c, i) => `${i + 1}\n${stamp(c.start, ",")} --> ${stamp(c.end, ",")}\n${c.text}\n`)
    .join("\n");
}

export function segmentsToVtt(segments: TranscriptionSegment[]): string {
  return "WEBVTT\n\n" + buildSubtitleCues(segments)
    .map((c) => `${stamp(c.start, ".")} --> ${stamp(c.end, ".")}\n${c.text}\n`)
    .join("\n");
}
