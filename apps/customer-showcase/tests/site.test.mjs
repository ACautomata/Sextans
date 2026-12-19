import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const html = await readFile(resolve(root, "index.html"), "utf8");

function sectionPosition(id) {
  const position = html.indexOf(`id="${id}"`);
  assert.notEqual(position, -1, `缺少 ${id} 部分`);
  return position;
}

test("客户内容按架构、能力、界面和角色的顺序呈现", () => {
  const ids = ["architecture", "capabilities", "interface", "roles"];
  assert.deepEqual(ids.map(sectionPosition), ids.map(sectionPosition).sort((a, b) => a - b));
});

test("分层框架包含四层、五项能力和贯穿保障", () => {
  for (const label of ["使用层", "研发层", "专业能力层", "数据支撑层", "贯穿保障"]) {
    assert.ok(html.includes(label), `分层图缺少 ${label}`);
  }
  assert.equal((html.match(/<article class="capability-item"/g) ?? []).length, 5);
  for (const name of ["知识库", "化合物库", "物性数据库", "配方规则库", "实验模板库"]) {
    assert.ok(html.includes(`id="capability-${({
      知识库: "knowledge", 化合物库: "compound", 物性数据库: "properties",
      配方规则库: "formulation", 实验模板库: "templates",
    })[name]}"`));
  }
});

test("页面内链接均有目标，本地资源均存在", () => {
  const anchors = [...html.matchAll(/href="#([^"]+)"/g)].map((match) => match[1]);
  for (const anchor of anchors) assert.ok(html.includes(`id="${anchor}"`), `无效锚点 ${anchor}`);
  const resources = [...html.matchAll(/(?:href|src)="(\.\/[^"]+)"/g)].map((match) => match[1]);
  for (const resource of resources) {
    assert.ok(existsSync(resolve(root, resource)), `缺少资源 ${resource}`);
  }
});

test("界面明确标为静态虚构示例，不包含外部请求或真实账号", () => {
  assert.ok(html.includes("静态界面示意 · 内容为虚构示例"));
  assert.ok(html.includes("不包含真实客户资料"));
  assert.doesNotMatch(html, /(?:src|href)="https?:\/\//i);
  assert.doesNotMatch(html, /admin1234|demo1234|sk-[A-Za-z0-9]/);
  assert.equal((html.match(/role="tab"/g) ?? []).length, 3);
});

test("专业结论保留使用边界", () => {
  assert.ok(html.includes("不替代量子化学计算或实验验证"));
  assert.ok(html.includes("不能替代专业安全评估、法规审查和实验验证"));
  assert.ok(html.includes("可查看他人会话，但不能修改、确认或交接他人会话"));
});
