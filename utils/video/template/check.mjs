import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

const lock = JSON.parse(readFileSync("brand.lock.json", "utf8"));
if (Object.keys(lock).length !== 4) {
  throw new Error("Incomplete Powercalc brand snapshot. Generate a fresh project.");
}
for (const [file, expected] of Object.entries(lock)) {
  const actual = createHash("sha256").update(readFileSync(file)).digest("hex");
  if (actual !== expected)
    throw new Error(
      file +
        " differs from the Powercalc template. Adjust the content in src/Tutorial.tsx or update the shared template.",
    );
}

const tutorial = readFileSync("src/Tutorial.tsx", "utf8");
if (!/<Step\b/.test(tutorial) || !/<ScreenFrame\b/.test(tutorial)) {
  throw new Error(
    "Use the shared Step and ScreenFrame components in src/Tutorial.tsx.",
  );
}
if (/\bfontFamily\s*:|["'`]#[a-f0-9]{3,8}\b|\b(?:rgb|hsl)a?\(/i.test(tutorial)) {
  throw new Error(
    "Use the shared typeface and colors from src/brand.ts. Keep native UI styling in a separate capture component.",
  );
}
console.log("Powercalc logo, palette, composition and layout verified.");
