import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Clock,
  Loader2,
  Plus,
  Radio,
  RefreshCw,
  Scissors,
  Trash2,
} from "lucide-react";
import { api } from "../api";
import type { LiveSession, LiveState, Project, StudioConfig } from "../types";

interface Props {
  onProjectQueued?: (project: Project) => void;
  currentConfig?: StudioConfig;
}

const STATUS: Record<string, { label: string; className: string }> = {
  live: {
    label: "в эфире",
    className: "text-[#6EE7B7] border-[#6EE7B7]/30 bg-[#6EE7B7]/10",
  },
  ending: {
    label: "ждём VOD",
    className: "text-[#FCD34D] border-[#FCD34D]/30 bg-[#FCD34D]/10",
  },
  processing: {
    label: "нарезается",
    className: "text-[#93C5FD] border-[#93C5FD]/30 bg-[#93C5FD]/10",
  },
  done: {
    label: "готово",
    className: "text-[#A1A1AA] border-white/[0.12] bg-white/[0.04]",
  },
  error: {
    label: "ошибка",
    className: "text-[#E57373] border-[#E57373]/30 bg-[#E57373]/10",
  },
};

function fmtOffset(sec: number | null | undefined): string {
  if (sec == null) return "--:--";
  const total = Math.max(0, Math.round(sec));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, "0");
  const ss = String(s).padStart(2, "0");
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function fmtWall(iso: string): string {
  if (!iso) return "";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return "";
  return dt.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export const LiveView: React.FC<Props> = ({ onProjectQueued, currentConfig }) => {
  const [state, setState] = useState<LiveState | null>(null);
  const [url, setUrl] = useState("");
  const [clipLen, setClipLen] = useState(60);
  const [preRoll, setPreRoll] = useState(10);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const aliveRef = useRef(true);

  const sessions = state?.sessions || [];
  const hotkey = state?.hotkey;
  const active = useMemo(
    () => sessions.find((s) => s.status === "live" || s.status === "ending") || null,
    [sessions]
  );

  const load = useCallback(async () => {
    try {
      const res = await api.liveState();
      if (aliveRef.current) setState(res);
    } catch {
      /* фоновая проверка — ошибки не показываем */
    }
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    void load();
    const timer = window.setInterval(() => {
      void load();
    }, 3000);
    return () => {
      aliveRef.current = false;
      window.clearInterval(timer);
    };
  }, [load]);

  const run = async (
    action: () => Promise<LiveState>,
    okMessage?: string
  ): Promise<void> => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await action();
      setState(res);
      if (res.project && onProjectQueued) onProjectQueued(res.project);
      if (okMessage) setNotice(okMessage);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCreate = (event: React.FormEvent) => {
    event.preventDefault();
    const clean = url.trim();
    if (!clean) return;
    void run(async () => {
      const res = await api.createLiveSession({
        url: clean,
        clip_len: clipLen,
        pre_roll: preRoll,
        config: currentConfig,
      });
      setUrl("");
      return res;
    }, "Слежение запущено — ставь метки хоткеем");
  };

  const handleMark = (session: LiveSession) => {
    void run(
      () => api.addLiveMark({ session_id: session.id }),
      "Метка поставлена"
    );
  };

  return (
    <div className="flex-1 overflow-y-auto p-6 space-y-6 bg-[#09090B]">
      <div className="max-w-5xl mx-auto space-y-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-lg font-bold text-white flex items-center gap-2">
              <Radio className="w-5 h-5 text-[#F4F4F5]" />
              Live-нарезка Twitch
            </h1>
            <p className="text-xs text-slate-400 mt-0.5">
              Вставь ссылку на идущий эфир, ставь метки хоткеем. После конца стрима
              приложение само скачает VOD и нарежет отмеченные моменты.
            </p>
          </div>
          <div className="text-[11px] text-slate-500 tabular-nums">
            Сессий: {sessions.length}
          </div>
        </div>

        {error && (
          <div className="rounded-xl bg-[#18181B] border border-[#E57373]/30 px-4 py-2.5 text-xs text-[#E57373]">
            {error}
          </div>
        )}
        {notice && (
          <div className="rounded-xl bg-[#18181B] border border-white/[0.12] px-4 py-2.5 text-xs text-[#D4D4D8]">
            {notice}
          </div>
        )}

        {/* Хоткей */}
        <div className="rounded-2xl bg-[#111113] border border-white/[0.07] p-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <span className="inline-flex items-center justify-center w-8 h-8 rounded-lg bg-[#18181B] border border-white/[0.08]">
                <Scissors className="w-4 h-4 text-[#F4F4F5] stroke-[1.5]" />
              </span>
              <div>
                <div className="text-xs font-semibold text-slate-200">
                  Метка момента:{" "}
                  <span className="px-1.5 py-0.5 rounded bg-[#18181B] border border-white/[0.12] text-[#F4F4F5]">
                    {(hotkey?.spec || "ctrl+alt+b").toUpperCase()}
                  </span>
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  Работает, даже когда окно свёрнуто или в фокусе игра/OBS.
                </div>
                <div className="text-[11px] text-slate-600 mt-0.5">
                  Сменить: BOCUT_LIVE_HOTKEY в .env, затем перезапустить приложение.
                </div>
              </div>
            </div>
            {hotkey && (
              <span
                className={`text-[11px] px-2 py-1 rounded-lg border ${
                  hotkey.registered
                    ? "text-[#6EE7B7] border-[#6EE7B7]/30 bg-[#6EE7B7]/10"
                    : "text-[#E57373] border-[#E57373]/30 bg-[#E57373]/10"
                }`}
              >
                {hotkey.registered ? "хоткей активен" : "хоткей не занят"}
              </span>
            )}
          </div>
          {hotkey && !hotkey.registered && hotkey.error && (
            <div className="mt-2 text-[11px] text-[#E57373]">{hotkey.error}</div>
          )}
        </div>

        {/* Новая сессия */}
        <form
          onSubmit={handleCreate}
          className="rounded-2xl bg-[#111113] border border-white/[0.07] p-4 space-y-3.5"
        >
          <div className="text-xs font-semibold text-slate-200 flex items-center gap-1.5">
            <Plus className="w-3.5 h-3.5 text-[#F4F4F5]" />
            Новый эфир
          </div>
          <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
            <div className="md:col-span-2">
              <label className="block text-[11px] text-slate-400 mb-1">
                Ссылка на идущий стрим Twitch
              </label>
              <input
                type="text"
                required
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://www.twitch.tv/имя_канала"
                className="w-full px-3 py-2 rounded-xl bg-[#09090B] border border-white/[0.07] text-xs text-white focus:outline-none focus:border-white/[0.16]"
              />
            </div>
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">
                Длина клипа, сек
              </label>
              <input
                type="number"
                min={15}
                max={300}
                step={5}
                value={clipLen}
                onChange={(e) => setClipLen(Number(e.target.value) || 60)}
                className="w-full px-3 py-2 rounded-xl bg-[#09090B] border border-white/[0.07] text-xs text-white focus:outline-none focus:border-white/[0.16]"
              />
            </div>
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">
                Секунд до нажатия
              </label>
              <input
                type="number"
                min={0}
                max={120}
                step={5}
                value={preRoll}
                onChange={(e) => setPreRoll(Number(e.target.value) || 0)}
                className="w-full px-3 py-2 rounded-xl bg-[#09090B] border border-white/[0.07] text-xs text-white focus:outline-none focus:border-white/[0.16]"
              />
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="submit"
              disabled={busy || !url.trim()}
              className="px-3.5 py-2 rounded-xl bg-[#FAFAFA] hover:bg-[#E4E4E7] text-[#09090B] disabled:opacity-45 text-xs font-semibold inline-flex items-center gap-1.5 transition"
            >
              {busy ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Radio className="w-3.5 h-3.5" />
              )}
              Начать слежение
            </button>
            <span className="text-[11px] text-slate-500">
              Клип: {clipLen} сек, из них {preRoll} сек до нажатия. Потом всё
              автоматически.
            </span>
          </div>
        </form>

        {/* Сессии */}
        {sessions.length === 0 ? (
          <div className="rounded-2xl bg-[#111113] border border-white/[0.07] px-4 py-8 text-center text-xs text-slate-500">
            Пока нет live-сессий. Вставь ссылку на стрим выше.
          </div>
        ) : (
          <div className="space-y-3">
            {sessions.map((session) => {
              const meta = STATUS[session.status] || STATUS.done;
              const marks = session.marks || [];
              const editable =
                session.status === "live" || session.status === "ending";
              const canMark = session.status === "live";
              return (
                <div
                  key={session.id}
                  className="rounded-2xl bg-[#111113] border border-white/[0.07] p-4 space-y-3"
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="text-sm font-semibold text-white truncate max-w-[420px]">
                          {session.channel || session.url}
                        </span>
                        <span
                          className={`text-[10px] px-2 py-0.5 rounded-full border ${meta.className}`}
                        >
                          {meta.label}
                        </span>
                        {session.id === active?.id && canMark && (
                          <span className="text-[10px] text-slate-500">
                            активная сессия для хоткея
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-slate-500 mt-1 truncate max-w-[640px]">
                        {session.title || session.url}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-1 text-[11px] text-slate-500 tabular-nums">
                        <span className="inline-flex items-center gap-1">
                          <Clock className="w-3 h-3" />
                          начало: {fmtWall(session.stream_started_at) || "—"}
                        </span>
                        <span>
                          клип {Math.round(session.clip_len)} сек
                          {session.pre_roll > 0
                            ? ` (−${Math.round(session.pre_roll)} сек)`
                            : ""}
                        </span>
                        <span>меток: {marks.length}</span>
                      </div>
                      {session.error_text && (
                        <div className="text-[11px] text-[#E57373] mt-1">
                          {session.error_text}
                        </div>
                      )}
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      {canMark && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => handleMark(session)}
                          className="px-2.5 py-1.5 rounded-lg bg-[#1A1E2B] hover:bg-[#242B3E] border border-[#2D354C] text-[11px] text-slate-200 inline-flex items-center gap-1 transition disabled:opacity-40"
                        >
                          <Scissors className="w-3 h-3" />
                          Метка
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() =>
                          void run(() => api.checkLiveSession(session.id))
                        }
                        className="px-2.5 py-1.5 rounded-lg bg-[#18181B] hover:bg-[#222226] border border-white/[0.08] text-[11px] text-slate-200 inline-flex items-center gap-1 transition disabled:opacity-40"
                      >
                        <RefreshCw className="w-3 h-3" />
                        Проверить
                      </button>
                      {session.status === "ending" && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() =>
                            void run(
                              () => api.finalizeLiveSession(session.id),
                              "Нарезка запущена"
                            )
                          }
                          className="px-2.5 py-1.5 rounded-lg bg-[#FAFAFA] hover:bg-[#E4E4E7] text-[#09090B] text-[11px] font-semibold inline-flex items-center gap-1 transition disabled:opacity-40"
                        >
                          <Scissors className="w-3 h-3" />
                          Нарезать
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => {
                          if (!window.confirm("Удалить live-сессию и её метки?")) {
                            return;
                          }
                          void run(() => api.deleteLiveSession(session.id));
                        }}
                        className="px-2 py-1.5 rounded-lg bg-[#18181B] hover:bg-[#2A1B1B] border border-white/[0.08] text-[11px] text-slate-400 hover:text-[#E57373] inline-flex items-center gap-1 transition disabled:opacity-40"
                      >
                        <Trash2 className="w-3 h-3" />
                      </button>
                    </div>
                  </div>

                  {marks.length > 0 && (
                    <div className="flex flex-wrap gap-1.5">
                      {marks.map((mark) => (
                        <span
                          key={mark.id}
                          className="group inline-flex items-center gap-1.5 px-2 py-1 rounded-lg bg-[#09090B] border border-white/[0.08] text-[11px] text-slate-300 tabular-nums"
                          title={fmtWall(mark.marked_at)}
                        >
                          <Scissors className="w-3 h-3 text-slate-500" />
                          {fmtOffset(mark.offset_sec)}
                          {mark.status === "queued" && (
                            <span className="text-[9px] text-[#6EE7B7]">
                              в нарезке
                            </span>
                          )}
                          {editable && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void run(() => api.deleteLiveMark(mark.id))
                              }
                              className="opacity-0 group-hover:opacity-100 text-slate-500 hover:text-[#E57373] transition disabled:opacity-0"
                              title="Удалить метку"
                            >
                              ×
                            </button>
                          )}
                        </span>
                      ))}
                    </div>
                  )}

                  {session.project_id && (
                    <div className="text-[11px] text-slate-500">
                      Проект создан — смотри вкладку «Проекты» или «Студия».
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
};
