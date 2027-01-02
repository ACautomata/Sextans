import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  AdminApiError,
  type AdminAccount,
  type AdminCorpus,
  type AdminDocument,
  type AdminTenant,
} from "@sextans/admin-api-client";
import { ADMIN_ROUTES, App, type AdminApi } from "./App";

const ACCOUNT: AdminAccount = {
  id: "01900000-0000-7000-8000-000000000001",
  username: "root-admin",
  email: null,
  display_name: "Root Admin",
};

const TENANT: AdminTenant = {
  id: "01900000-0000-7000-8000-000000000020",
  name: "示例电池材料有限公司",
  slug: "acme",
};

const CORPUS: AdminCorpus = {
  corpus_id: "01900000-0000-7000-8000-000000000030",
  name: "内部报告库",
  source_type: "internal_report",
  visibility: "tenant",
  allowed_roles: [],
  document_count: 1,
};

const FAILED_DOCUMENT: AdminDocument = {
  document_id: "01900000-0000-7000-8000-000000000040",
  corpus_id: CORPUS.corpus_id,
  title: "中试报告",
  filename: "report.pdf",
  archive_path: null,
  archive_filename: null,
  status: "failed",
  error: "文档没有可解析的文本内容：report.pdf",
  version: 1,
  created_at: "2027-01-02T08:00:00+00:00",
  updated_at: "2027-01-02T08:01:00+00:00",
};

const INDEXED_DOCUMENT: AdminDocument = {
  document_id: "01900000-0000-7000-8000-000000000041",
  corpus_id: CORPUS.corpus_id,
  title: "企业研发报告",
  filename: "report.md",
  archive_path: null,
  archive_filename: null,
  status: "indexed",
  error: null,
  version: 1,
  created_at: "2027-01-02T09:00:00+00:00",
  updated_at: "2027-01-02T09:01:00+00:00",
};

function createApi(overrides: Partial<AdminApi> = {}): AdminApi {
  return {
    me: vi.fn().mockResolvedValue(ACCOUNT),
    login: vi.fn().mockResolvedValue(ACCOUNT),
    logout: vi.fn().mockResolvedValue(undefined),
    bootstrapStatus: vi.fn().mockResolvedValue(true),
    bootstrap: vi.fn().mockResolvedValue(ACCOUNT),
    listAuditLogs: vi.fn().mockResolvedValue([]),
    listTenants: vi.fn().mockResolvedValue([TENANT]),
    listCorpora: vi.fn().mockResolvedValue([CORPUS]),
    listDocuments: vi.fn().mockResolvedValue([FAILED_DOCUMENT]),
    uploadDocument: vi.fn(),
    retryDocument: vi.fn(),
    unpublishDocument: vi.fn(),
    ...overrides,
  };
}

function selectFile(name: string, content = "报告内容", type = "text/markdown") {
  const file = new File([content], name, { type });
  const input = screen.getByLabelText("文档文件");
  fireEvent.change(input, { target: { files: [file] } });
  return file;
}

describe("admin document ingestion panel", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", ADMIN_ROUTES.home);
  });

  it("lists documents with their status and failure reason", async () => {
    const api = createApi();
    render(<App api={api} />);

    expect(await screen.findByRole("heading", { name: "企业文档录入" })).toBeInTheDocument();
    expect(await screen.findByText("report.pdf")).toBeInTheDocument();
    expect(screen.getByText("失败")).toBeInTheDocument();
    expect(screen.getByText("文档没有可解析的文本内容：report.pdf")).toBeInTheDocument();
    expect(api.listCorpora).toHaveBeenCalledWith(TENANT.id);
    expect(api.listDocuments).toHaveBeenCalledWith(TENANT.id, CORPUS.corpus_id);
  });

  it("uploads a single document into an existing corpus and refreshes its status", async () => {
    const uploadDocument = vi.fn().mockResolvedValue({
      corpus: CORPUS,
      documents: [
        {
          document_id: INDEXED_DOCUMENT.document_id,
          title: "企业研发报告",
          filename: "report.md",
          status: "pending",
          reason: null,
          version: 1,
        },
      ],
      skipped: [],
      archive: null,
    });
    const listDocuments = vi
      .fn()
      .mockResolvedValueOnce([FAILED_DOCUMENT])
      .mockResolvedValueOnce([INDEXED_DOCUMENT]);
    const api = createApi({ uploadDocument, listDocuments });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    const file = selectFile("report.md");
    fireEvent.change(screen.getByLabelText("文档标题（可选）"), {
      target: { value: "企业研发报告" },
    });
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(
      await screen.findByText("已提交「企业研发报告」，状态：待解析"),
    ).toBeInTheDocument();
    expect(uploadDocument).toHaveBeenCalledTimes(1);
    const input = uploadDocument.mock.calls[0][0];
    expect(input.tenantId).toBe(TENANT.id);
    expect(input.corpusId).toBe(CORPUS.corpus_id);
    expect(input.corpusName).toBeUndefined();
    expect(input.title).toBe("企业研发报告");
    expect(input.file).toBe(file);
    expect(await screen.findByText("已索引")).toBeInTheDocument();
    expect(listDocuments).toHaveBeenLastCalledWith(TENANT.id, CORPUS.corpus_id);
  });

  it("creates a new restricted corpus with allowed roles and uploads into it", async () => {
    const createdCorpus: AdminCorpus = {
      ...CORPUS,
      corpus_id: "01900000-0000-7000-8000-000000000031",
      name: "企业研发报告",
      visibility: "restricted",
      allowed_roles: ["member"],
    };
    const listCorpora = vi
      .fn()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([createdCorpus]);
    const listDocuments = vi.fn().mockResolvedValue([INDEXED_DOCUMENT]);
    const uploadDocument = vi.fn().mockResolvedValue({
      corpus: createdCorpus,
      documents: [
        {
          document_id: INDEXED_DOCUMENT.document_id,
          title: "企业研发报告",
          filename: "report.md",
          status: "pending",
          reason: null,
          version: 1,
        },
      ],
      skipped: [],
      archive: null,
    });
    const api = createApi({ listCorpora, listDocuments, uploadDocument });
    render(<App api={api} />);

    await screen.findByRole("heading", { name: "企业文档录入" });
    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "新建语料库" })).toBeChecked(),
    );
    fireEvent.change(screen.getByLabelText("语料库名称"), {
      target: { value: "企业研发报告" },
    });
    fireEvent.change(screen.getByLabelText("可见性"), {
      target: { value: "restricted" },
    });
    fireEvent.click(screen.getByLabelText("成员"));
    selectFile("report.md");
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    await waitFor(() => expect(uploadDocument).toHaveBeenCalledTimes(1));
    const input = uploadDocument.mock.calls[0][0];
    expect(input.tenantId).toBe(TENANT.id);
    expect(input.corpusId).toBeUndefined();
    expect(input.corpusName).toBe("企业研发报告");
    expect(input.visibility).toBe("restricted");
    expect(input.allowedRoles).toEqual(["member"]);
    expect(await screen.findByText("已索引")).toBeInTheDocument();
    expect(listDocuments).toHaveBeenLastCalledWith(TENANT.id, createdCorpus.corpus_id);
  });

  it("rejects a restricted new corpus without allowed roles before uploading", async () => {
    const uploadDocument = vi.fn();
    const api = createApi({
      listCorpora: vi.fn().mockResolvedValue([]),
      listDocuments: vi.fn().mockResolvedValue([]),
      uploadDocument,
    });
    render(<App api={api} />);

    await screen.findByRole("heading", { name: "企业文档录入" });
    fireEvent.change(await screen.findByLabelText("语料库名称"), {
      target: { value: "企业研发报告" },
    });
    fireEvent.change(screen.getByLabelText("可见性"), {
      target: { value: "restricted" },
    });
    selectFile("report.md");
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "受限语料库需要至少一个允许角色",
    );
    expect(uploadDocument).not.toHaveBeenCalled();
  });

  it("uploads an archive and shows success and skip reasons per member", async () => {
    const uploadDocument = vi.fn().mockResolvedValue({
      corpus: CORPUS,
      documents: [
        {
          document_id: INDEXED_DOCUMENT.document_id,
          title: "一季度报告",
          filename: "report.md",
          status: "pending",
          reason: null,
          version: 1,
        },
      ],
      skipped: [
        {
          path: "docs/notes.txt",
          filename: "notes.txt",
          reason:
            "不支持的文件格式：.txt（支持 PDF、Word（.docx）、Excel（.xlsx/.xlsm）、Markdown、HTML）",
        },
        {
          path: "docs/nested.zip",
          filename: "nested.zip",
          reason: "嵌套压缩包不递归解析：docs/nested.zip",
        },
      ],
      archive: { filename: "bundle.zip", kind: "zip" as const },
    });
    const api = createApi({ uploadDocument });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    selectFile("bundle.zip", "zip-bytes", "application/zip");
    fireEvent.change(
      screen.getByLabelText("文档标题覆盖（可选，每行「包内路径=标题」）"),
      { target: { value: "docs/report.md=一季度报告" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(await screen.findByText("已提交 1 份文档，跳过 2 项")).toBeInTheDocument();
    const input = uploadDocument.mock.calls[0][0];
    expect(input.title).toBeUndefined();
    expect(input.titleOverrides).toEqual({ "docs/report.md": "一季度报告" });
    expect(input.file.name).toBe("bundle.zip");

    expect(await screen.findByRole("heading", { name: "录入结果" })).toBeInTheDocument();
    expect(screen.getByText("成功")).toBeInTheDocument();
    expect(screen.getAllByText("跳过")).toHaveLength(2);
    expect(screen.getByText("docs/notes.txt")).toBeInTheDocument();
    expect(screen.getByText("嵌套压缩包不递归解析：docs/nested.zip")).toBeInTheDocument();
    expect(screen.getByText("一季度报告")).toBeInTheDocument();
  });

  it("shows the rejection reason when an archive violates the safety rules", async () => {
    const uploadDocument = vi
      .fn()
      .mockRejectedValue(
        new AdminApiError(400, "INVALID_INPUT", "压缩包包含路径穿越成员：../evil.md"),
      );
    const api = createApi({ uploadDocument });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    selectFile("bundle.tar.gz", "tar-bytes", "application/gzip");
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "压缩包包含路径穿越成员：../evil.md",
    );
    expect(uploadDocument).toHaveBeenCalledTimes(1);
  });

  it("rejects malformed title override lines before uploading", async () => {
    const uploadDocument = vi.fn();
    const api = createApi({ uploadDocument });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    selectFile("bundle.zip", "zip-bytes", "application/zip");
    fireEvent.change(
      screen.getByLabelText("文档标题覆盖（可选，每行「包内路径=标题」）"),
      { target: { value: "missing-separator" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "标题覆盖格式应为「包内路径=标题」，每行一条",
    );
    expect(uploadDocument).not.toHaveBeenCalled();
  });

  it("shows the reason when an unsupported format is rejected", async () => {
    const uploadDocument = vi
      .fn()
      .mockRejectedValue(
        new AdminApiError(
          400,
          "INVALID_INPUT",
          "不支持的文件格式：.txt（支持 PDF、Word（.docx）、Excel（.xlsx/.xlsm）、Markdown、HTML）",
        ),
      );
    const api = createApi({ uploadDocument });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    selectFile("notes.txt", "纯文本", "text/plain");
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "不支持的文件格式：.txt（支持 PDF、Word（.docx）、Excel（.xlsx/.xlsm）、Markdown、HTML）",
    );
    expect(screen.getByText("report.pdf")).toBeInTheDocument();
  });

  it("retries a failed document and refreshes its status", async () => {
    const retriedDocument: AdminDocument = {
      ...FAILED_DOCUMENT,
      status: "pending",
      error: null,
      updated_at: "2027-01-02T08:05:00+00:00",
    };
    const retryDocument = vi.fn().mockResolvedValue(retriedDocument);
    const listDocuments = vi
      .fn()
      .mockResolvedValueOnce([FAILED_DOCUMENT])
      .mockResolvedValueOnce([retriedDocument]);
    const api = createApi({ retryDocument, listDocuments });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    fireEvent.click(screen.getByRole("button", { name: "重试 report.pdf" }));

    expect(await screen.findByText("已重新入队「中试报告」，状态：待解析")).toBeInTheDocument();
    expect(retryDocument).toHaveBeenCalledWith(TENANT.id, FAILED_DOCUMENT.document_id);
    expect(await screen.findByText("待解析")).toBeInTheDocument();
    expect(listDocuments).toHaveBeenLastCalledWith(TENANT.id, CORPUS.corpus_id);
  });

  it("unpublishes an indexed document and shows it as archived", async () => {
    const archivedDocument: AdminDocument = { ...INDEXED_DOCUMENT, status: "archived" };
    const unpublishDocument = vi.fn().mockResolvedValue(archivedDocument);
    const listDocuments = vi
      .fn()
      .mockResolvedValueOnce([INDEXED_DOCUMENT])
      .mockResolvedValueOnce([archivedDocument]);
    const api = createApi({ unpublishDocument, listDocuments });
    render(<App api={api} />);

    await screen.findByText("report.md");
    fireEvent.click(screen.getByRole("button", { name: "下架 report.md" }));

    expect(await screen.findByText("已下架「企业研发报告」")).toBeInTheDocument();
    expect(unpublishDocument).toHaveBeenCalledWith(TENANT.id, INDEXED_DOCUMENT.document_id);
    expect(await screen.findByText("已下架")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "下架 report.md" })).not.toBeInTheDocument();
  });

  it("shows the archive source path of a document ingested from an archive", async () => {
    const archivedMember: AdminDocument = {
      ...INDEXED_DOCUMENT,
      document_id: "01900000-0000-7000-8000-000000000042",
      title: "report.md",
      filename: "report.md",
      archive_path: "docs/report.md",
      archive_filename: "bundle.zip",
    };
    const api = createApi({ listDocuments: vi.fn().mockResolvedValue([archivedMember]) });
    render(<App api={api} />);

    expect(await screen.findByText("docs/report.md")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "来源" })).toBeInTheDocument();
  });

  it("labels parsed, unknown and English API failures in Chinese", async () => {
    const parsedDocument: AdminDocument = { ...INDEXED_DOCUMENT, status: "parsed" };
    const mysteryDocument: AdminDocument = {
      ...INDEXED_DOCUMENT,
      document_id: "01900000-0000-7000-8000-000000000043",
      filename: "mystery.md",
      status: "waiting-for-worker" as AdminDocument["status"],
    };
    const api = createApi({
      listDocuments: vi.fn().mockResolvedValue([parsedDocument, mysteryDocument]),
    });
    render(<App api={api} />);

    expect(await screen.findByText("已解析")).toBeInTheDocument();
    expect(screen.getByText("未知状态")).toBeInTheDocument();
    expect(screen.queryByText("解析中")).not.toBeInTheDocument();
    expect(screen.queryByText("waiting-for-worker")).not.toBeInTheDocument();
  });

  it("maps English document API errors to a Chinese reason", async () => {
    const uploadDocument = vi
      .fn()
      .mockRejectedValue(new AdminApiError(503, "UPSTREAM_UNAVAILABLE", "upstream unavailable"));
    const api = createApi({ uploadDocument });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    selectFile("report.md");
    fireEvent.click(screen.getByRole("button", { name: "上传文档" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "管理端暂时不可用，请稍后重试",
    );
  });

  it("shows the reason when retrying a document fails", async () => {
    const retryDocument = vi
      .fn()
      .mockRejectedValue(new AdminApiError(409, "CONFLICT", "只有失败的文档可以重试"));
    const api = createApi({ retryDocument });
    render(<App api={api} />);

    await screen.findByText("report.pdf");
    fireEvent.click(screen.getByRole("button", { name: "重试 report.pdf" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("只有失败的文档可以重试");
  });
});
