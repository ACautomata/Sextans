export function Composer({
  value,
  onChange,
  onSubmit,
  disabled = false,
  sending = false,
}: {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  disabled?: boolean;
  sending?: boolean;
}) {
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
          value={value}
          onChange={(event) => onChange(event.target.value)}
          placeholder={disabled ? "归档会话只读" : "描述你的研发目标…"}
          rows={2}
          disabled={disabled}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
        />
        <div className="composer-actions">
          <span className="composer-hint">自动运行中 · 仅在需要时请您确认</span>
          <button
            type="submit"
            className="btn btn-primary btn-sm"
            disabled={disabled || sending || !value.trim()}
          >
            发送
          </button>
        </div>
      </div>
    </form>
  );
}
