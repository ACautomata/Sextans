export function Composer({
  value,
  onChange,
  onSubmit,
  onStop,
  disabled = false,
  readOnlyReason = "归档会话只读",
  sending = false,
  running = false,
  interrupted = false,
  waiting = false,
  busy = false,
  stopping = false,
}: {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop?: () => void;
  disabled?: boolean;
  readOnlyReason?: string;
  sending?: boolean;
  running?: boolean;
  interrupted?: boolean;
  waiting?: boolean;
  busy?: boolean;
  stopping?: boolean;
}) {
  const mailboxInput = busy || waiting;
  const locked = disabled || ((running || interrupted) && !mailboxInput);
  const placeholder = disabled
    ? readOnlyReason
    : interrupted
      ? "等待您确认后继续…"
      : mailboxInput
        ? "助手正在处理…"
      : waiting
        ? "等待异步结果 · 可继续补充要求"
        : busy
          ? "助手处理中 · 可继续补充要求"
      : running
        ? "助手正在处理…"
        : "描述你的研发目标…";
  const hint = interrupted
    ? "等待您确认 · 请先处理上方确认事项"
    : waiting
      ? "等待异步操作 · 新输入将在恢复后处理"
      : busy
        ? "助手忙碌 · 新输入将进入任务信箱"
    : running
      ? "助手处理中 · 可随时停止"
      : "自动运行中 · 仅在需要时请您确认";
  return (
    <form
      className="composer"
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit();
      }}
    >
      <div className="composer-box">
        <textarea
          className="composer-input"
          aria-label="研发目标"
          value={value}
          onChange={(event) => onChange(event.target.value)}
          placeholder={placeholder}
          rows={2}
          disabled={locked}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              if (event.nativeEvent.isComposing || event.keyCode === 229) return;
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
        />
        <div className="composer-actions">
          <span className="composer-hint">{hint}</span>
          <div className="composer-buttons">
            {(running || waiting) && onStop && (
              <button
                type="button"
                className="btn btn-danger btn-sm stop-btn"
                disabled={stopping}
                onClick={onStop}
              >
                {stopping ? "正在停止…" : waiting && !running ? "取消等待" : "停止"}
              </button>
            )}
            <button
              type="submit"
              className="btn btn-primary btn-sm"
              disabled={locked || sending || !value.trim()}
            >
              发送
            </button>
          </div>
        </div>
      </div>
    </form>
  );
}
