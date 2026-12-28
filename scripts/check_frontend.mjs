import fs from "node:fs";

const html = fs.readFileSync("src/app/api/static/index.html", "utf8");
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
if (scripts.length === 0) {
  throw new Error("No inline script found in index.html");
}
for (const script of scripts) {
  new Function(script[1]);
}
for (const requiredText of [
  "invalid_arguments: '参数校验失败'",
  "runtime_error: '命令退出非零'",
  "退出码 ${resultPayload.exit_code}",
  "已运行 ${summarizeCommand(command)}",
  "已编辑 ",
  "已读取 ",
  "同步到工作区",
  "/workspace/apply",
]) {
  if (!html.includes(requiredText)) {
    throw new Error(`Missing frontend status contract: ${requiredText}`);
  }
}
console.log(`JavaScript syntax OK (${scripts.length} script block)`);
