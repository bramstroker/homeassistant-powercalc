import {
  copyFileSync,
  cpSync,
  mkdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";

const name = process.argv[2];
if (!/^[a-z0-9][a-z0-9-]*$/.test(name ?? "")) {
  throw new Error(
    "Specify a video name, e.g. node utils/video/create.mjs energy-groups-en",
  );
}
const root = fileURLToPath(new URL("../../", import.meta.url));
const target = resolve(root, "work", name);
const website = join(root, "website");
const css = readFileSync(join(website, "index.html"), "utf8");
const colors = {};
for (const token of [
  "bg",
  "text",
  "muted",
  "accent",
  "accent-dark",
  "panel",
  "line",
  "sun",
]) {
  const hex = css.match(
    new RegExp("--" + token + ":\\s*(#[0-9a-f]{6});", "i"),
  )?.[1];
  if (!hex) throw new Error("Missing website color --" + token);
  colors[token.replace("-dark", "Dark")] = hex;
}

mkdirSync(join(root, "work"), { recursive: true });
mkdirSync(target);
cpSync(join(root, "utils/video/template"), target, { recursive: true });
mkdirSync(join(target, "public"));
copyFileSync(
  join(website, "assets/powercalc-logo.svg"),
  join(target, "public/powercalc-logo.svg"),
);
writeFileSync(
  join(target, "src/brand.ts"),
  "export const colors = " + JSON.stringify(colors, null, 2) + " as const;\n",
);

// Freeze the shared design for this release, even when the project is archived separately.
const lock = {};
for (const file of [
  "public/powercalc-logo.svg",
  "src/brand.ts",
  "src/index.tsx",
  "src/Powercalc.tsx",
]) {
  lock[file] = createHash("sha256")
    .update(readFileSync(join(target, file)))
    .digest("hex");
}
writeFileSync(
  join(target, "brand.lock.json"),
  JSON.stringify(lock, null, 2) + "\n",
);
console.log("Created " + target);
