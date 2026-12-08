import { readFile, writeFile } from "node:fs/promises";
import { build } from "esbuild";

const path = (relative) => new URL(relative, import.meta.url);
const result = await build({
  entryPoints: [path("./panel.js").pathname],
  write: false,
  bundle: true,
  platform: "browser",
  format: "iife",
  target: "es2022",
  legalComments: "inline",
  minify: true,
});
const template = await readFile(path("./panel.html"), "utf8");
const css = await readFile(path("./panel.css"), "utf8");
const script = result.outputFiles[0].text.replace(/<\/script/gi, "<\\/script");
await writeFile(
  path("../plugins/telemetria/server/panel.html"),
  template.replace("/* INLINE_CSS */", () => css).replace("/* INLINE_SCRIPT */", () => script),
);
