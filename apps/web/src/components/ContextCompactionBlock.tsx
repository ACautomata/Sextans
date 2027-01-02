import { useEffect, useState, type FormEvent } from "react";
import type { CompactionSettings } from "@sextans/api-client";
import type { ContextUsage } from "../stream";

export interface CompactionSettingsInput {
  trigger_fraction: number;
  tail_fraction: number;
}

function formatTokens(value: number): string {
  return String(Math.round(value)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function formatPercent(fraction: number): string {
  return `${Math.round(fraction * 1000) / 10}%`;
}

function percentText(fraction: number): string {
  return String(Math.round(fraction * 10000) / 100);
}

function parsePercent(text: string): number | null {
  if (text.trim() === "") return null;
  const value = Number(text);
  return Number.isFinite(value) ? value : null;
}

function fractionFromPercent(percent: number): number {
  return Math.round(percent * 100) / 10000;
}

function fractionValidationReason(triggerPercent: number | null, tailPercent: number | null): string | null {
  if (triggerPercent === null) return "压缩阈值必须是数值";
  if (tailPercent === null) return "保留比例必须是数值";
  if (triggerPercent <= 0) return "压缩阈值必须大于 0";
  if (triggerPercent > 100) return "压缩阈值必须不超过 100%";
  if (tailPercent <= 0) return "保留比例必须大于 0";
  if (tailPercent > 100) return "保留比例必须不超过 100%";
  if (tailPercent >= triggerPercent) return "保留比例必须小于压缩阈值";
  return null;
}

export function ContextCompactionBlock({
  usage = null,
  settings = null,
  settingsError = null,
  onSaveSettings,
}: {
  usage?: ContextUsage | null;
  settings?: CompactionSettings | null;
  settingsError?: string | null;
  onSaveSettings?: (input: CompactionSettingsInput) => Promise<CompactionSettings>;
}) {
  const [applied, setApplied] = useState<CompactionSettings | null>(settings);
  const [triggerInput, setTriggerInput] = useState(settings ? percentText(settings.trigger_fraction) : "");
  const [tailInput, setTailInput] = useState(settings ? percentText(settings.tail_fraction) : "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setApplied(settings);
    if (settings) {
      setTriggerInput(percentText(settings.trigger_fraction));
      setTailInput(percentText(settings.tail_fraction));
    }
  }, [settings]);

  const budget = applied?.input_budget_tokens ?? usage?.inputBudgetTokens ?? null;
  const triggerFraction = applied?.trigger_fraction ?? usage?.triggerFraction ?? null;
  const tailFraction = applied?.tail_fraction ?? usage?.tailFraction ?? null;
  const usageTokens = usage?.tokens ?? null;
  const usagePercent = budget !== null && usageTokens !== null
    ? Math.min(100, Math.max(0, (usageTokens / budget) * 100))
    : 0;
  const canSave = applied !== null && typeof onSaveSettings === "function";

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!onSaveSettings || saving) return;
    const triggerPercent = parsePercent(triggerInput);
    const tailPercent = parsePercent(tailInput);
    const reason = fractionValidationReason(triggerPercent, tailPercent);
    if (reason !== null || triggerPercent === null || tailPercent === null) {
      setError(reason ?? "压缩设置不合法");
      setSaved(false);
      return;
    }
    setSaving(true);
    setError(null);
    setSaved(false);
    try {
      const result = await onSaveSettings({
        trigger_fraction: fractionFromPercent(triggerPercent),
        tail_fraction: fractionFromPercent(tailPercent),
      });
      setApplied(result);
      setTriggerInput(percentText(result.trigger_fraction));
      setTailInput(percentText(result.tail_fraction));
      setSaved(true);
    } catch (failure) {
      setError(
        failure instanceof Error && failure.message
          ? failure.message
          : "保存压缩设置失败，请稍后重试",
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="ctx-block ctx-compaction" aria-label="上下文用量与压缩">
      <h3 className="ctx-label">上下文用量与压缩</h3>
      {settingsError && (
        <p className="error" role="status">{settingsError}</p>
      )}
      {budget !== null && triggerFraction !== null && tailFraction !== null ? (
        <>
          <div
            className="ctx-usage-meter"
            role="progressbar"
            aria-label="上下文用量"
            aria-valuemin={0}
            aria-valuemax={budget}
            aria-valuenow={usageTokens ?? 0}
          >
            <span className="ctx-usage-fill" style={{ width: `${usagePercent}%` }} />
            <span
              className="ctx-usage-trigger"
              role="img"
              aria-label={`压缩阈值 ${formatPercent(triggerFraction)}`}
              style={{ left: `${Math.round(triggerFraction * 10000) / 100}%` }}
            />
            <span
              className="ctx-usage-tail"
              role="img"
              aria-label={`保留比例 ${formatPercent(tailFraction)}`}
              style={{ left: `${Math.round(tailFraction * 10000) / 100}%` }}
            />
          </div>
          <p className="ctx-meta">
            {usageTokens === null
              ? "暂无上下文用量"
              : `上下文用量 ${formatTokens(usageTokens)}（占输入预算 ${Math.round(usagePercent)}%）`}
          </p>
          <p className="ctx-meta">上下文压缩：超过压缩阈值后自动压缩，保留比例决定保留的最新消息尾部。</p>
          <p className="ctx-meta">{`输入预算 ${formatTokens(budget)}`}</p>
          {applied && (
            <p className="ctx-meta">{`上下文窗口 ${formatTokens(applied.context_window_tokens)}`}</p>
          )}
          {canSave && (
            <form className="ctx-compaction-form" noValidate onSubmit={submit}>
              <label className="ctx-field">
                <span>压缩阈值（%）</span>
                <input
                  aria-label="压缩阈值"
                  type="number"
                  step="0.1"
                  min="0"
                  max="100"
                  value={triggerInput}
                  onChange={(event) => setTriggerInput(event.target.value)}
                />
              </label>
              <label className="ctx-field">
                <span>保留比例（%）</span>
                <input
                  aria-label="保留比例"
                  type="number"
                  step="0.1"
                  min="0"
                  max="100"
                  value={tailInput}
                  onChange={(event) => setTailInput(event.target.value)}
                />
              </label>
              <button className="btn btn-sm" type="submit" disabled={saving}>保存</button>
              {error && <p className="error" role="alert">{error}</p>}
              {saved && !error && <p className="ctx-meta" role="status">已保存</p>}
            </form>
          )}
        </>
      ) : (
        !settingsError && <p className="ctx-empty">正在读取压缩设置…</p>
      )}
    </section>
  );
}
