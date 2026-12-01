import { useApp } from "../store";
import type { Model } from "../api";

interface ModelDownloadDialogProps {
  modelName: string;
  onDownload: (modelId: Model["id"]) => void;
  onCancel: () => void;
}

export function ModelDownloadDialog({ modelName, onDownload, onCancel }: ModelDownloadDialogProps) {
  const { t, models } = useApp();
  const offered = models.filter((m) => !m.cached);
  const modelTitle = (id: Model["id"]) => (id === "220m" ? t("models.small") : id === "v2" ? t("models.v2") : t("models.large"));

  return (
    <div className="modal-backdrop" onClick={onCancel}>
      <div className="modal" style={{ width: "min(460px, 92vw)" }} onClick={(e) => e.stopPropagation()}>
        <div style={{ textAlign: "center", marginBottom: "var(--sp-6)" }}>
          <h3 className="h3" style={{ marginBottom: "var(--sp-2)" }}>
            {t("modelDialog.title")}
          </h3>
          <p className="muted" style={{ fontSize: 14, margin: 0, lineHeight: 1.6 }}>
            {t("modelDialog.message", { model: modelName })}
          </p>
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: "var(--sp-3)", marginBottom: "var(--sp-4)" }}>
          {offered.map((m) => (
            <button
              key={m.id}
              className="btn btn-soft"
              style={{ justifyContent: "flex-start", padding: "var(--sp-4)", gap: "var(--sp-4)", textAlign: "left" }}
              onClick={() => onDownload(m.id)}
            >
              <span
                style={{
                  fontFamily: "var(--font-mono)",
                  fontSize: 14,
                  fontWeight: 700,
                  color: "var(--gold-shimmer)",
                  flex: "0 0 auto",
                }}
              >
                {m.parameters}
              </span>
              <span style={{ fontWeight: 600, fontSize: 14 }}>
                {modelTitle(m.id)}
              </span>
            </button>
          ))}
        </div>

        <div style={{ display: "flex", justifyContent: "flex-end" }}>
          <button className="btn btn-ghost sm" onClick={onCancel}>
            {t("modelDialog.cancel")}
          </button>
        </div>
      </div>
    </div>
  );
}
