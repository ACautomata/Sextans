import { type ChangeEvent, type FormEvent, useEffect, useState } from "react";
import type {
  AdminCorpus,
  AdminDocument,
  AdminIngestionReceipt,
  AdminTenant,
} from "@sextans/admin-api-client";
import type { AdminApi } from "./api";
import { adminErrorMessage } from "./errorMessage";

type CorpusMode = "existing" | "new";
type Visibility = "tenant" | "restricted";
type AllowedRole = "member" | "viewer";
type ResultOutcome = "success" | "skipped" | "failed";

const STATUS_LABELS: Record<string, string> = {
  pending: "待解析",
  parsed: "已解析",
  indexed: "已索引",
  failed: "失败",
  archived: "已下架",
};

const UNKNOWN_STATUS_LABEL = "未知状态";

const OUTCOME_LABELS: Record<ResultOutcome, string> = {
  success: "成功",
  skipped: "跳过",
  failed: "失败",
};

const ROLE_OPTIONS: Array<{ value: AllowedRole; label: string }> = [
  { value: "member", label: "成员" },
  { value: "viewer", label: "只读查看者" },
];

const SUPPORTED_ACCEPT =
  ".pdf,.docx,.xlsx,.xlsm,.md,.markdown,.html,.htm,.zip,.tar.gz,.tgz,.gz";

interface DocumentIngestionPanelProps {
  api: AdminApi;
}

interface UploadResultRow {
  key: string;
  filename: string;
  title: string;
  outcome: ResultOutcome;
  detail: string;
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? UNKNOWN_STATUS_LABEL;
}

function errorMessage(error: unknown): string {
  return adminErrorMessage(error, "操作失败，请稍后重试");
}

function isArchiveFile(name: string): boolean {
  const lowered = name.toLowerCase();
  return (
    lowered.endsWith(".zip") ||
    lowered.endsWith(".tar.gz") ||
    lowered.endsWith(".tgz")
  );
}

function parseTitleOverrides(input: string): Record<string, string> {
  const overrides: Record<string, string> = {};
  for (const rawLine of input.split("\n")) {
    const line = rawLine.trim();
    if (!line) continue;
    const separator = line.indexOf("=");
    const path = separator > 0 ? line.slice(0, separator).trim() : "";
    const title = separator > 0 ? line.slice(separator + 1).trim() : "";
    if (!path || !title) {
      throw new Error("标题覆盖格式应为「包内路径=标题」，每行一条");
    }
    overrides[path] = title;
  }
  return overrides;
}

function uploadResultRows(receipt: AdminIngestionReceipt): UploadResultRow[] {
  const rows: UploadResultRow[] = receipt.documents.map((document) => ({
    key: `document-${document.document_id}`,
    filename: document.filename,
    title: document.title,
    outcome:
      document.status === "pending"
        ? "success"
        : document.status === "skipped"
          ? "skipped"
          : "failed",
    detail:
      document.status === "pending"
        ? `状态：${statusLabel(document.status)}`
        : document.reason === "duplicate"
          ? "与语料库内已有文档内容相同，跳过重复录入"
          : (document.reason ?? "—"),
  }));
  for (const skip of receipt.skipped) {
    rows.push({
      key: `skip-${skip.path}`,
      filename: skip.path,
      title: "—",
      outcome: "skipped",
      detail: skip.reason,
    });
  }
  return rows;
}

export function DocumentIngestionPanel({ api }: DocumentIngestionPanelProps) {
  const [tenants, setTenants] = useState<AdminTenant[]>([]);
  const [tenantId, setTenantId] = useState("");
  const [corpora, setCorpora] = useState<AdminCorpus[]>([]);
  const [corpusMode, setCorpusMode] = useState<CorpusMode>("existing");
  const [corpusId, setCorpusId] = useState("");
  const [corpusName, setCorpusName] = useState("");
  const [visibility, setVisibility] = useState<Visibility>("tenant");
  const [allowedRoles, setAllowedRoles] = useState<AllowedRole[]>([]);
  const [title, setTitle] = useState("");
  const [titleOverrides, setTitleOverrides] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [documents, setDocuments] = useState<AdminDocument[]>([]);
  const [result, setResult] = useState<AdminIngestionReceipt | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionKey, setActionKey] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    let cancelled = false;
    async function loadTenants() {
      try {
        const loaded = await api.listTenants();
        if (cancelled) return;
        setTenants(loaded);
        setTenantId((current) => current || loaded[0]?.id || "");
      } catch (loadError) {
        if (!cancelled) setError(errorMessage(loadError));
      }
    }
    void loadTenants();
    return () => {
      cancelled = true;
    };
  }, [api]);

  useEffect(() => {
    if (!tenantId) return;
    let cancelled = false;
    async function loadCorpora() {
      try {
        const loaded = await api.listCorpora(tenantId);
        if (cancelled) return;
        setCorpora(loaded);
        setCorpusMode(loaded.length > 0 ? "existing" : "new");
        setCorpusId(loaded[0]?.corpus_id ?? "");
      } catch (loadError) {
        if (!cancelled) setError(errorMessage(loadError));
      }
    }
    void loadCorpora();
    return () => {
      cancelled = true;
    };
  }, [api, tenantId]);

  useEffect(() => {
    if (!tenantId || corpusMode !== "existing" || !corpusId) {
      setDocuments([]);
      return;
    }
    let cancelled = false;
    async function loadDocuments() {
      try {
        const loaded = await api.listDocuments(tenantId, corpusId);
        if (!cancelled) setDocuments(loaded);
      } catch (loadError) {
        if (!cancelled) setError(errorMessage(loadError));
      }
    }
    void loadDocuments();
    return () => {
      cancelled = true;
    };
  }, [api, tenantId, corpusMode, corpusId, reloadToken]);

  function toggleRole(role: AllowedRole) {
    setAllowedRoles((current) =>
      current.includes(role) ? current.filter((item) => item !== role) : [...current, role],
    );
  }

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    setFile(event.target.files?.[0] ?? null);
  }

  async function handleUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setNotice(null);
    if (!tenantId) {
      setError("请选择租户");
      return;
    }
    if (corpusMode === "existing" && !corpusId) {
      setError("请选择已有语料库");
      return;
    }
    if (corpusMode === "new" && !corpusName.trim()) {
      setError("请填写新建语料库名称");
      return;
    }
    if (corpusMode === "new" && visibility === "restricted" && allowedRoles.length === 0) {
      setError("受限语料库需要至少一个允许角色");
      return;
    }
    if (!file) {
      setError("请选择要上传的文档");
      return;
    }
    const archive = isArchiveFile(file.name);
    let overrides: Record<string, string> | undefined;
    if (archive) {
      try {
        overrides = parseTitleOverrides(titleOverrides);
      } catch (overrideError) {
        setError(errorMessage(overrideError));
        return;
      }
    }
    setBusy(true);
    try {
      const receipt = await api.uploadDocument({
        tenantId,
        corpusId: corpusMode === "existing" ? corpusId : undefined,
        corpusName: corpusMode === "new" ? corpusName.trim() : undefined,
        visibility: corpusMode === "new" ? visibility : undefined,
        allowedRoles: corpusMode === "new" ? allowedRoles : undefined,
        title: archive ? undefined : title.trim() || undefined,
        titleOverrides: overrides,
        file,
      });
      setResult(receipt);
      if (receipt.archive) {
        const submitted = receipt.documents.length;
        const skipped = receipt.skipped.length;
        setNotice(
          skipped > 0
            ? `已提交 ${submitted} 份文档，跳过 ${skipped} 项`
            : `已提交 ${submitted} 份文档`,
        );
      } else {
        const uploaded = receipt.documents[0];
        setNotice(
          uploaded
            ? `已提交「${uploaded.title}」，状态：${statusLabel(uploaded.status)}`
            : `已提交到语料库「${receipt.corpus.name}」`,
        );
      }
      setFile(null);
      setTitle("");
      setTitleOverrides("");
      const refreshed = await api.listCorpora(tenantId);
      setCorpora(refreshed);
      setCorpusMode("existing");
      setCorpusId(receipt.corpus.corpus_id);
      setReloadToken((current) => current + 1);
    } catch (uploadError) {
      setError(errorMessage(uploadError));
    } finally {
      setBusy(false);
    }
  }

  const archiveSelected = file !== null && isArchiveFile(file.name);
  const resultRows = result ? uploadResultRows(result) : [];

  async function runDocumentAction(
    document: AdminDocument,
    action: "retry" | "unpublish",
  ) {
    if (!tenantId) return;
    setError(null);
    setNotice(null);
    setActionKey(`${action}:${document.document_id}`);
    try {
      if (action === "retry") {
        const updated = await api.retryDocument(tenantId, document.document_id);
        setNotice(`已重新入队「${document.title}」，状态：${statusLabel(updated.status)}`);
      } else {
        await api.unpublishDocument(tenantId, document.document_id);
        setNotice(`已下架「${document.title}」`);
      }
      setReloadToken((current) => current + 1);
    } catch (actionError) {
      setError(errorMessage(actionError));
    } finally {
      setActionKey(null);
    }
  }

  return (
    <section className="admin-panel" aria-labelledby="document-ingestion-heading">
      <h2 id="document-ingestion-heading">企业文档录入</h2>
      <form className="admin-form" onSubmit={handleUpload}>
        <label className="admin-field">
          租户
          <select value={tenantId} onChange={(event) => setTenantId(event.target.value)}>
            {tenants.map((tenant) => (
              <option key={tenant.id} value={tenant.id}>
                {tenant.name}
              </option>
            ))}
          </select>
        </label>

        <fieldset className="admin-fieldset">
          <legend>语料库</legend>
          <label className="admin-choice">
            <input
              type="radio"
              name="corpus-mode"
              checked={corpusMode === "existing"}
              onChange={() => setCorpusMode("existing")}
              disabled={corpora.length === 0}
            />
            选择已有语料库
          </label>
          <label className="admin-choice">
            <input
              type="radio"
              name="corpus-mode"
              checked={corpusMode === "new"}
              onChange={() => setCorpusMode("new")}
            />
            新建语料库
          </label>
        </fieldset>

        {corpusMode === "existing" ? (
          <label className="admin-field">
            语料库
            <select
              value={corpusId}
              onChange={(event) => setCorpusId(event.target.value)}
              disabled={corpora.length === 0}
            >
              {corpora.length === 0 ? <option value="">暂无可用语料库</option> : null}
              {corpora.map((corpus) => (
                <option key={corpus.corpus_id} value={corpus.corpus_id}>
                  {corpus.name}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <>
            <label className="admin-field">
              语料库名称
              <input
                value={corpusName}
                onChange={(event) => setCorpusName(event.target.value)}
                placeholder="例如：企业研发报告"
              />
            </label>
            <label className="admin-field">
              可见性
              <select
                value={visibility}
                onChange={(event) => setVisibility(event.target.value as Visibility)}
              >
                <option value="tenant">全租户可见</option>
                <option value="restricted">仅允许角色可见</option>
              </select>
            </label>
            <fieldset className="admin-fieldset">
              <legend>允许角色</legend>
              {ROLE_OPTIONS.map((role) => (
                <label className="admin-choice" key={role.value}>
                  <input
                    type="checkbox"
                    checked={allowedRoles.includes(role.value)}
                    onChange={() => toggleRole(role.value)}
                  />
                  {role.label}
                </label>
              ))}
            </fieldset>
          </>
        )}

        <label className="admin-field">
          文档文件
          <input type="file" accept={SUPPORTED_ACCEPT} onChange={handleFileChange} />
        </label>
        {archiveSelected ? (
          <label className="admin-field">
            文档标题覆盖（可选，每行「包内路径=标题」）
            <textarea
              rows={3}
              value={titleOverrides}
              onChange={(event) => setTitleOverrides(event.target.value)}
              placeholder={"docs/report.md=第一季度报告"}
            />
          </label>
        ) : (
          <label className="admin-field">
            文档标题（可选）
            <input value={title} onChange={(event) => setTitle(event.target.value)} />
          </label>
        )}

        {error ? (
          <p className="admin-error" role="alert">
            {error}
          </p>
        ) : null}
        {notice ? (
          <p className="admin-success" role="status">
            {notice}
          </p>
        ) : null}

        <button className="admin-button" type="submit" disabled={busy}>
          {busy ? "正在上传…" : "上传文档"}
        </button>
      </form>

      {resultRows.length > 0 ? (
        <section className="admin-results" aria-labelledby="ingestion-result-heading">
          <h2 id="ingestion-result-heading">录入结果</h2>
          <table className="admin-table">
            <thead>
              <tr>
                <th>文件</th>
                <th>标题</th>
                <th>结果</th>
                <th>说明</th>
              </tr>
            </thead>
            <tbody>
              {resultRows.map((row) => (
                <tr key={row.key}>
                  <td>{row.filename}</td>
                  <td>{row.title}</td>
                  <td className={`admin-result admin-result--${row.outcome}`}>
                    {OUTCOME_LABELS[row.outcome]}
                  </td>
                  <td>{row.detail}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : null}

      <section className="admin-documents" aria-labelledby="document-list-heading">
        <h2 id="document-list-heading">文档列表</h2>
        {documents.length === 0 ? (
          <p>暂无文档</p>
        ) : (
          <table className="admin-table">
            <thead>
              <tr>
                <th>文档</th>
                <th>来源</th>
                <th>状态</th>
                <th>失败原因</th>
                <th>更新时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {documents.map((document) => (
                <tr key={document.document_id}>
                  <td>
                    {document.filename}
                    {document.title !== document.filename ? (
                      <span className="admin-muted">（{document.title}）</span>
                    ) : null}
                  </td>
                  <td>{document.archive_path ?? "—"}</td>
                  <td>{statusLabel(document.status)}</td>
                  <td>{document.error ?? "—"}</td>
                  <td>{document.updated_at ?? "—"}</td>
                  <td>
                    {document.status === "failed" ? (
                      <button
                        className="admin-button admin-button--ghost"
                        type="button"
                        aria-label={`重试 ${document.filename}`}
                        disabled={actionKey !== null}
                        onClick={() => void runDocumentAction(document, "retry")}
                      >
                        重试
                      </button>
                    ) : null}
                    {document.status !== "archived" ? (
                      <button
                        className="admin-button admin-button--ghost"
                        type="button"
                        aria-label={`下架 ${document.filename}`}
                        disabled={actionKey !== null}
                        onClick={() => void runDocumentAction(document, "unpublish")}
                      >
                        下架
                      </button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </section>
  );
}
