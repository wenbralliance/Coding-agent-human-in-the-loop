import fs from "node:fs";

const html = fs.readFileSync("src/app/api/static/index.html", "utf8");
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
if (scripts.length === 0) {
  throw new Error("No inline script found in index.html");
}
for (const script of scripts) {
  new Function(script[1]);
}
console.log(`JavaScript syntax OK (${scripts.length} script block)`);
